"""Experiment-only interventions and content-free per-request measurements for verified.run_agent."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile


PREFERENCES = {
    "E": "Prefer read_file and search_text for reading and searching files.",
    "F": "Prefer shell commands such as rg and sed for reading and searching files.",
    "G": "Choose either dedicated tools or shell commands for reading and searching files.",
}
PROGRAMS = frozenset("rg grep sed cat head tail awk find ls git python python3 pytest tox unittest".split())


def _grace(run):
    def start(**options):
        # Use the frozen runner's bounded wait, without a second poll or a second output page.
        if options.get("background") is True and options.get("purpose", "task") == "task":
            options.update(background=False, yield_time_ms=2000)
        return run(**options)
    return start


def _programs(command):
    """Only recognize simple command heads. Never store an unknown token or a command argument."""
    heads = re.findall(r"(?:^|[|;&\n])\s*(?:\w+=\S+\s+)*(?:[./\w-]*/)?([\w.-]+)", command)
    return sorted(PROGRAMS.intersection(heads))


def _category(command, programs):
    if re.search(r"\b(?:pytest|runtests|unittest|tox|nosetests)\b", command):
        return "test"
    if re.search(r"\bgit\s+diff\b", command):
        return "diff"
    if re.search(r"\bsed\s+-\w*i|\bgit\s+apply\b", command):
        return "edit"
    for label, names in (("search", {"rg", "grep", "find"}), ("read", {"cat", "sed", "head", "tail"}),
                         ("script", {"python", "python3"}), ("inspect", {"git", "ls"})):
        if names.intersection(programs):
            return label
    return "unknown"


def _shell_lines(command, args, result):
    # Only count an unambiguous single-file slice. Pipelines, dynamic paths and partial pages are unknown.
    if result.get("exit_code") != 0 or result.get("truncated") or re.search(r"[|&<>`$*?\n]", command):
        return
    try:
        parts = shlex.split(command)
    except ValueError:
        return
    lines = result.get("output", "").splitlines()
    if len(parts) == 2 and parts[0] == "cat":
        first = 1
    elif len(parts) == 4 and parts[:2] == ["sed", "-n"] and (m := re.fullmatch(r"(\d+),(\d+)p", parts[2])):
        first = int(m[1])
    else:
        return
    if re.fullmatch(r"[\w./-]+", parts[-1]) and not parts[-1].startswith("-"):
        path = Path(args.get("cwd") or ".") / parts[-1]
        for n, text in enumerate(lines, first):
            yield str(path), n, text


def _lines(name, args, result):
    if name == "read_file":
        for line in result.get("content", "").splitlines():
            if m := re.match(r"(\d+): (.*)", line):
                yield result["path"], int(m[1]), m[2]
    elif name == "search_text":
        for match in result.get("matches", []):
            for item in [match, *match.get("context", [])]:
                yield match["path"], item["line"], item["text"]
    elif name == "run_command":
        yield from _shell_lines(args.get("command", ""), args, result)


def _command_stats(args, result):
    command = args.get("command") or ""
    programs = _programs(command)
    return dict(programs=programs, category=_category(command, programs), background=args.get("background") is True,
                command_only=set(args) == {"command"}, running=result.get("complete") is False)


def _poll_stats(args, result):
    default = "immediate" if "offset" in args or "output_mode" in args else "completion"
    wait = args.get("wait", default)
    empty = result.get("complete") is False and not result.get("output")
    return dict(wait=wait if wait in ("completion", "immediate", "output") else "unknown",
                terminal=result.get("complete") is True, empty=empty)


class Snapshots:
    """Local Git checkout only. Keep patches private, outside both the test tree and exported rows."""

    def __init__(self, root):
        self.root = root
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        self.patches = []

    def git(self, *args, env=None):
        return subprocess.check_output(["git", *args], cwd=self.root, env=env, timeout=30)

    def __call__(self, turn):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"), GIT_OBJECT_DIRECTORY=tmp,
                       GIT_ALTERNATE_OBJECT_DIRECTORIES=str(Path(self.root).resolve() / ".git/objects"))
            self.git("read-tree", self.base, env=env)
            self.git("add", "-A", env=env)
            patch = self.git("diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary", self.base, env=env)
        if not patch:
            return 0
        if patch not in self.patches:
            self.patches.append(patch)
        return self.patches.index(patch) + 1


class Probe:
    """One per ordinary solve. Only rows are exported; checkpoint writes private patches separately."""

    def __init__(self, group, checkpoint=None):
        if group not in tuple("ABCDEFG"):
            raise ValueError("Unknown experiment group")
        self.group = group
        self.checkpoint = checkpoint
        self.rows = []
        self.previous = []
        self.seen = set()
        self.pending = {}
        self.known = set()

    def configure(self, tools, fixed):
        self.known = {s["function"]["name"] for s in tools.schemas}
        if self.group == "C":
            tools.tool_schemas = copy.deepcopy(tools.tool_schemas)
            command = next(s["function"] for s in tools.tool_schemas if s["function"]["name"] == "run_command")
            command["description"] = "Run command synchronously. Set background=true only for independent work."
            command["parameters"]["properties"]["background"]["description"] = "Return job_id immediately"
        elif self.group == "D":
            tools.process_manager.run = _grace(tools.process_manager.run)
        elif self.group in PREFERENCES:
            text = fixed[0]["content"]
            if text.count("Prefer dedicated tools.") != 1:
                raise ValueError("Unexpected frozen instructions")
            fixed[0]["content"] = text.replace("Prefer dedicated tools.", PREFERENCES[self.group])

    def request(self, messages):
        # Hash logical messages in memory to detect mutations as well as replacement/removal.
        current = [hashlib.sha256(json.dumps(m, sort_keys=True).encode()).digest() for m in messages]
        common = next((i for i, pair in enumerate(zip(current, self.previous)) if pair[0] != pair[1]),
                      min(len(current), len(self.previous)))
        for msg in messages:
            if msg.get("role") == "tool" and (key := msg.get("tool_call_id")) in self.pending:
                self.pending.pop(key)["projected"] = len(msg["content"])
        self.rows.append(dict(prefix=common, removed=len(self.previous) - common,
                              chars=sum(len(str(m.get("content") or "")) for m in messages), tools=[]))
        self.previous = current

    def _tool(self, function, message):
        name = function["name"] if function["name"] in self.known else "other"
        result = json.loads(message["content"])
        stats = dict(name=name, raw=len(message["content"]), ms=message.get("tool_ms"), ok=bool(result.get("ok")),
                     truncated=bool(result.get("truncated")))
        try:
            args = json.loads(function["arguments"])
        except (ValueError, TypeError):
            return stats
        if not isinstance(args, dict) or not result.get("ok") and "exit_code" not in result:
            return stats
        if name == "run_command":
            stats.update(_command_stats(args, result))
        elif name == "poll_command":
            stats.update(_poll_stats(args, result))
        if "exit_code" in result:
            stats["exit"] = result["exit_code"]
        lines = list(_lines(name, args, result))
        if lines:
            before = len(self.seen)
            self.seen.update(lines)
            stats.update(lines=len(lines), repeated=len(lines) - (len(self.seen) - before))
        return stats

    def observe(self, calls, results):
        by_id = {m["tool_call_id"]: m for m in results}
        row = self.rows[-1]
        for call in calls:
            stats = self._tool(call["function"], by_id[call["id"]])
            row["tools"].append(stats)
            self.pending[call["id"]] = stats
        if self.checkpoint:
            row["patch"] = self.checkpoint(len(self.rows))
