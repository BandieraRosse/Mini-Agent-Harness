"""Aggregate post-compaction behavior using only existing local checkpoint data."""
from bisect import bisect_left
from collections import Counter
import json

from miniagent.budget import estimate_tokens, history_tokens


READS = {"read_history", "read_tool_result"}
RETRIEVAL = READS | {"search_history"}


def _boundaries(data, counts):
    end = data.get("context_start", 0)
    if type(end) is not int or not 0 <= end <= len(data["messages"]):
        raise ValueError
    bounds = []
    for report in data.get("compact_reports", []):
        stop = report["boundary"]
        if type(stop) is not int or not (bounds[-1] if bounds else 0) <= stop <= end:
            raise ValueError
        for field in ("before", "after"):
            value = report[field]
            if type(value) is not int or value < 0:
                raise ValueError
            counts[field + "_tokens"] += value
        counts["compactions"] += 1
        counts["manual"] += report.get("manual") is True
        if stop:
            bounds.append(stop)
    if end and (not bounds or bounds[-1] != end):
        counts["unreported_boundaries"] += 1
        bounds.append(end)
    return bounds


def _tasks(data, counts):
    starts = []
    for key, row in data.get("turn_usage", {}).items():
        start = int(key)
        if not 0 <= start < len(data["messages"]):
            raise ValueError
        starts.append(start)
        if "post_compact_requests" in row:
            n, offered = row["post_compact_requests"], row["history_offered"]
            if type(n) is not int or type(offered) is not int or not 0 <= offered <= n:
                raise ValueError
            counts["tracked_requests"] += n
            counts["offered_requests"] += offered
            counts["tracked_tasks"] += n > 0
            counts["offered_tasks"] += offered > 0
    return sorted(starts)


def _object(text):
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


class Followup:
    def __init__(self, counts):
        self.counts = counts
        self.files = {}
        self.paths = set()
        self.commands = {}
        self.ids = {}
        self.hits = {}
        self.converted = set()
        self.search_tasks = set()
        self.read_tasks = set()

    def observe(self, pos, batch, start, boundary, call, message):
        fn = call["function"]
        name = fn["name"]
        args = _object(fn.get("arguments"))
        result = _object(message.get("content"))
        ok = result.get("ok") is True
        if boundary:
            self.counts["post_results"] += 1
            if name in RETRIEVAL:
                self.counts[name] += 1
                self.counts["lookup_tokens"] += estimate_tokens([call]) + history_tokens(message, name)
                if ok:
                    self.lookup(name, start, batch, pos, args, result)
        if ok and name == "read_file":
            self.file(pos, boundary, args, result)
        if ok and name == "run_command":
            self.command(pos, boundary, args)
        self.ids[message["tool_call_id"]] = pos

    def file(self, pos, boundary, args, result):
        path = result.get("path", args.get("path"))
        page = (path, args.get("offset") or 1, args.get("column") or 0, args.get("limit") or 200)
        text = result.get("content")
        if not isinstance(path, str) or not isinstance(text, str):
            return
        if boundary:
            self.counts["reads"] += 1
            self.counts["same_path"] += path in self.paths
            if page in self.files:
                old, content = self.files[page]
                self.counts["repeat_page"] += 1
                self.counts["cross_page"] += old <= boundary
                self.counts["same_page_text" if content == text else "changed_page_text"] += 1
                self.counts["cross_same_text"] += old <= boundary and content == text
        self.files[page] = pos, text
        self.paths.add(path)

    def command(self, pos, boundary, args):
        command = args.get("command")
        if not isinstance(command, str):
            return
        key = (args.get("cwd") or ".", command)
        if boundary:
            self.counts["commands"] += 1
            if key in self.commands:
                self.counts["repeat_command"] += 1
                self.counts["cross_command"] += self.commands[key] <= boundary
        self.commands[key] = pos

    def lookup(self, name, start, batch, pos, args, result):
        if name == "search_history":
            self.counts["successful_searches"] += 1
            if start is not None:
                self.search_tasks.add(start)
            items = result.get("items", [])
            if items:
                self.counts["hits"] += 1
                if start is not None:
                    self.counts["tracked_hits"] += 1
                    for item in items:
                        self.hits[start, item["id"]] = pos
            return
        self.counts["successful_reads"] += 1
        if start is None:
            return
        self.read_tasks.add(start)
        target = args.get("id") if name == "read_history" else self.ids.get(args.get("tool_call_id"))
        search = self.hits.get((start, target))
        if search and search < batch:
            self.converted.add(search)


def measure(data):
    counts = Counter(sessions=1)
    bounds = _boundaries(data, counts)
    if not bounds:
        return counts
    counts["compacted"] = 1
    starts = _tasks(data, counts)
    observer = Followup(counts)
    pending = {}
    tasks = set()
    for pos, msg in enumerate(data["messages"], 1):
        if msg["role"] != "tool":
            pending = {c["id"]: c for c in msg.get("tool_calls", [])}
            batch = pos
            index = bisect_left(starts, pos)
            start = starts[index - 1] if index else None
            index = bisect_left(bounds, pos)
            boundary = bounds[index - 1] if index else 0
            if boundary and msg["role"] == "assistant" and start is not None:
                tasks.add(start)
        else:
            call = pending.pop(msg["tool_call_id"])
            observer.observe(pos, batch, start, boundary, call, msg)
    counts.update(post_tasks=len(tasks), new_tasks=sum(i >= bounds[0] for i in tasks),
                  search_tasks=len(observer.search_tasks), read_tasks=len(observer.read_tasks),
                  converted=len(observer.converted))
    return counts


def report(counts):
    def rate(num, denom):
        return round(counts[num] / counts[denom], 4) if counts[denom] else None

    return dict(counts=counts, hit_rate=rate("hits", "successful_searches"),
                read_after_hit_rate=rate("converted", "tracked_hits"),
                repeat_page_rate=rate("repeat_page", "reads"),
                repeat_command_rate=rate("repeat_command", "commands"))
