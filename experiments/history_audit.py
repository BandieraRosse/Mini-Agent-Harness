"""Local, read-only aggregate audit. Never emit filenames, labels or message text."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

from miniagent import storage
from miniagent.budget import estimate_tokens, model_observation
from miniagent.sessions import read_checkpoint
from . import history_followup

OBSERVE = {"read_file", "search_text", "run_command"}
READ = {"read_history", "read_tool_result"}
REFERENCE = re.compile(r"(?:\bID|归档|#|read_history\(\s*(?:id\s*=\s*)?)\s*[:：#]?\s*(\d{1,8})\b", re.I)


def references(summary, messages, end):
    body = re.sub(r"^\[Working memory through archive ID \d+\.[^\]]*\]", "", summary)
    return {n for match in REFERENCE.finditer(body) if 0 < (n := int(match[1])) <= end
            and messages[n-1]["role"] == "tool"}


def observations(messages):
    pending = {}
    for pos, msg in enumerate(messages, 1):
        if msg["role"] != "tool":
            pending = {c["id"]: c["function"] for c in msg.get("tool_calls", [])}
            continue
        fn = pending.pop(msg["tool_call_id"])
        name = fn["name"]
        if name not in OBSERVE | READ:
            yield pos, "other", None, None
            continue
        try:
            args = json.loads(fn["arguments"])
            result = json.loads(msg["content"])
        except ValueError:
            args = result = None
        if not isinstance(args, dict) or not isinstance(result, dict) or result.get("ok") is not True:
            yield pos, name, None, None
            continue
        key = (name, json.dumps(args, sort_keys=True))
        yield pos, name, key, model_observation(msg, name)["content"]


def measure(data):
    messages = data["messages"]
    reports = data.get("compact_reports", [])
    end = data.get("context_start", 0)
    if type(end) is not int or not 0 <= end <= len(messages):
        raise ValueError
    counts = Counter(sessions=1, nonempty=int(bool(messages)), compacted=int(bool(end)),
                     reports=len(reports), after_messages=len(messages)-end if end else 0)
    if end:
        refs = references(data.get("summary", ""), messages, end)
        counts["summary_with_result_id"] = int(bool(refs))
        counts["result_ids"] = len(refs)
    retained = {i for i, _ in data.get("context_refs", [])}
    last, before, subjects = {}, {}, set()
    for pos, name, key, body in observations(messages):
        post = 0 < end < pos
        counts["results"] += 1
        counts["post_results"] += post
        if name == "other":
            continue
        counts[name] += 1
        counts["post_" + name] += post
        if key is None or name in READ:
            continue
        counts["ok_" + name] += 1
        field = {"read_file": "path", "search_text": "query", "run_command": "command"}[name]
        subject = json.loads(key[1]).get(field)
        if isinstance(subject, str):
            counts["same_subject_" + name] += (name, subject) in subjects
            subjects.add((name, subject))
        if key in last:
            counts["same_args_" + name] += 1
            if last[key] == body:
                counts["same_result_" + name] += 1
                counts["same_tokens_" + name] += estimate_tokens(body)
        last[key] = body
        if not post:
            before[key] = (pos, body)
        elif key in before:
            old_id, old_body = before[key]
            counts["cross_" + name] += 1
            if old_body == body:
                counts["cross_same_" + name] += 1
                if old_id not in retained:
                    counts["cross_archived_tokens"] += estimate_tokens(body)
    return counts


def scan(directories, seen, metric=measure):
    totals = Counter()
    for directory in directories:
        for path in storage.checked(directory).glob("*.json"):
            try:
                data = read_checkpoint(path)
                if data["id"] != path.stem:
                    raise ValueError
                if data["id"] in seen:
                    totals["duplicates"] += 1
                    continue
                counts = metric(data)
                seen.add(data["id"])
                totals.update(counts)
            except (OSError, ValueError, AttributeError, TypeError, KeyError, RecursionError, OverflowError):
                totals["skipped"] += 1
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", action="store_true", help="also inspect ~/.miniagent/sessions")
    parser.add_argument("--followup", action="store_true", help="measure all recorded compact boundaries and subsequent use")
    args = parser.parse_args()
    seen = set()
    dirs = (storage.workspace_root(w["path"]) / "sessions" for w in storage.workspaces())
    metric = history_followup.measure if args.followup else measure
    result = {"central": scan(dirs, seen, metric)}
    if args.legacy:
        result["legacy"] = scan([Path.home() / ".miniagent" / "sessions"], seen, metric)
    if args.followup:
        result = {key: history_followup.report(value) for key, value in result.items()}
    print(json.dumps(result, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
