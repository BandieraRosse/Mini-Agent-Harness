"""Run a Luna source repair in a disposable copy. See docs/validation.md."""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from miniagent.budget import preview_result
from miniagent.config import Preferences, load_saved_api_key
from miniagent.core import Agent
from miniagent.sessions import Session
from miniagent.tools import SCHEMAS, ToolRegistry, _schema
from scripts.benchmark_luna import BenchmarkAgent, ROOT, Relay, emit

FILES = {"budget.py": "CONTEXT_TOKENS", "compaction.py": "recent"}
EXPECTED = {"CONTEXT_TOKENS": 256000, "recent": 4000}
TEST = """import unittest
from pkg.budget import CONTEXT_TOKENS
from pkg.compaction import Budgets

class Defaults(unittest.TestCase):
    def test_window(self):
        self.assertEqual(CONTEXT_TOKENS, 256000)

    def test_recent(self):
        self.assertEqual(Budgets().recent, 4000)
"""


def assignment(text, name, value):
    pattern = rf"(?m)^(\s*{name}(?:: int)? = )[\d_]+$"
    updated, count = re.subn(pattern, lambda m: m[1] + str(value), text)
    if count != 1:
        raise ValueError(f"Expected one assignment for {name}")
    return updated


class RepairTools:
    parallel_safe = set()
    schemas = [
        _schema("run_command", "Run diagnose (tests and verbose fixture audit) or verify (tests only).",
                {"command": {"type": "string"}}, ["command"]),
        _schema("read_file", "Inspect budget.py or compaction.py.", {"path": {"type": "string"}}, ["path"]),
        _schema("edit_default", "Edit one integer default in a Python source file.",
                {"path": {"type": "string"}, "name": {"type": "string"}, "value": {"type": "integer"}},
                ["path", "name", "value"]),
        next(s for s in SCHEMAS
             if s['function']['name'] == 'read_history'),
    ]

    def __init__(self, folder, session, length):
        self.folder, self.length = folder, length
        self.trace = folder / "events.jsonl"
        self.reader = ToolRegistry(folder, SimpleNamespace(), None, session.redact)
        self.reader.bind_session(session)

    def check(self):
        return subprocess.run([sys.executable, "-B", "-m", "unittest", "test_defaults", "-q"],
                              cwd=self.folder, capture_output=True, text=True)

    def execute(self, name, args):
        key = args.get("path") or args.get("command") or str(args.get("id"))
        if name == "run_command" and key in ("verify", "diagnose"):
            proc = self.check()
            output = proc.stderr
            if key == "diagnose":
                # Reproducible verbose load fixture. The test failure above is real.
                row = "Fixture audit: historical observation retained for inspection; checksum and line count verified.\n"
                output += (row * (self.length // len(row) + 1))[:self.length]
                output += "\nEnd of fixture audit. See the test results above."
            result = {"ok": proc.returncode == 0, "exit_code": proc.returncode, "output": output}
        elif name == "read_history":
            result = self.reader.execute(name, args)
        elif key in FILES and name in ("read_file", "edit_default"):
            path = self.folder / "pkg" / key
            content = path.read_text(encoding="utf-8")
            if name == "read_file":
                result = {"ok": True, "content": content}
            elif args.get("name") == FILES[key] and type(args.get("value")) is int:
                path.write_text(assignment(content, FILES[key], args["value"]), encoding="utf-8")
                result = {"ok": True}
            else:
                result = {"ok": False, "error": "Unknown setting or invalid value"}
        else:
            result = {"ok": False, "error": "Unsupported action"}
        revision = hashlib.sha256(b"".join((self.folder/"pkg"/f).read_bytes() for f in FILES)).hexdigest()[:12]
        emit(self.trace, dict(event="tool", name=name, key=key, ok=result["ok"], revision=revision))
        return result


class RepairAgent(BenchmarkAgent):
    def request_messages(self, *args, **kwargs):
        messages = super().request_messages(*args, **kwargs)
        if self.mode != "B" or len(messages) > len(self.fixed):
            return messages
        # The newest call group can exceed the entire sliding window. Preserve its
        # protocol envelope with the runtime's normal archive-backed result preview.
        full = Agent.request_messages(self, *args, **kwargs)
        start = len(full) - 1
        while start > len(self.fixed) and full[start]["role"] == "tool":
            start -= 1
        return self.fixed + [preview_result(msg, 2000) for msg in full[start:]]

    def compact(self, force=False):
        before = self._request_size(Agent.request_messages(self, fit=False))
        changed = self.mode == "C" and Agent.compact(self, force)
        if changed:
            emit(self.tools.trace, dict(event="compaction", before=before,
                 after=self._request_size(Agent.request_messages(self, fit=False)),
                 fallback=self.session.data.get("context_failure", False)))
        return changed


def run(folder, mode, large, repeat):
    folder.mkdir(parents=True, exist_ok=False)
    pkg = folder / "pkg"
    pkg.mkdir()
    (pkg/"__init__.py").touch()
    for source, name in FILES.items():
        shutil.copyfile(ROOT/"miniagent"/source, pkg/source)
        path = pkg/source
        path.write_text(assignment(path.read_text(encoding="utf-8"), name, EXPECTED[name]//(repeat+2)),
                        encoding="utf-8")
    (folder/"test_defaults.py").write_text(TEST, encoding="utf-8")
    session = Session(folder, "openai", "gpt-6-luna", save=False)
    config = Preferences().config(provider="openai", model="gpt-6-luna", timeout=180)
    client = Relay(config, load_saved_api_key(config, ROOT))
    client.trace = folder/"events.jsonl"
    tools = RepairTools(folder, session, 699000 if large else 73300)
    ui = Mock(take_pending_inputs=Mock(return_value=[]))
    agent = RepairAgent(client, session, tools, [{"role":"system","content":
        "Use tools to complete the task. Prefix your final response with [final_answer]. "
        "Recover archived user requirements with read_history when necessary."}], ui,
        max_rounds=12, context_tokens=256000 if large or mode != "C" else 44000)
    agent.mode = mode
    prompt = ("Repair the incorrect release defaults in budget.py and compaction.py. "
              "First run diagnose once to reproduce the failures, then fix the two Python files and run verify. "
              "Release requirements: CONTEXT_TOKENS=256000 and recent=4000. "
              f"End the final answer with the literal LU-{70+repeat} without punctuation or formatting.")
    started = time.monotonic()
    done = agent.run(prompt)
    answer = session.messages[-1].get("content") or ""
    emit(client.trace, dict(event="finish", final=done, tests=tools.check().returncode==0,
                            constraint=answer.rstrip().endswith(f"LU-{70+repeat}"),
                            seconds=round(time.monotonic()-started, 3)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--large", action="store_true")
    args = parser.parse_args()
    for repeat, modes in ([(0, "C")] if args.large else [(0,"ABC"), (1,"CBA")]):
        for mode in modes:
            run(args.directory/f"{repeat}-{mode}", mode, args.large, repeat)
