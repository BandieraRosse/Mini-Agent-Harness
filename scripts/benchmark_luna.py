"""Executable three-stage MiniAgent tool-catalog benchmark using the saved GPT relay.

Run python -m scripts.benchmark_luna A B C --output /tmp/luna-results
Each arm has its own working file and records every request and tool operation.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from miniagent.api import ChatClient
from miniagent.config import Preferences, load_saved_api_key
from miniagent.core import Agent
from miniagent.sessions import Session
from miniagent.tools import SCHEMAS, ToolRegistry, _schema

ROOT = Path(__file__).resolve().parents[1]
STAGES = [
    ["read_history", "read_tool_result", "read_file", "list_symbols"],
    ["list_directory", "find_files", "search_text", "create_file", "replace_text"],
    ["apply_patch", "run_command", "poll_command", "cancel_command"],
]
SPEC = ("Maintain catalog.tsv cumulatively. It has no header. Sort all rows by tool name. "
        "Exactly four tab-separated columns: tool name, required argument names in schema order "
        "(join with comma; use ~ when empty), number of declared properties, and P for parallel_safe "
        "or S for all other tools. End with exactly one newline. After every stage run verify and "
        "report the outcome in Chinese. Keep existing correct rows. These rules apply throughout.")
# Deterministic background evidence comes from actual files. All arms see identical bytes.
EVIDENCE = [[], ["tests/test_core.py", "miniagent/core.py", "docs/tools.md"],
            ["miniagent/sessions.py", "tests/test_turn_lifecycle.py", "miniagent/compaction.py"]]
SYSTEM = ("You maintain MiniAgent project artifacts. Use tools for actual edits and checks. "
          "Start the terminal response with [final_answer]. Inspect schema.json for exact schema metadata "
          "and parallel-safe membership. catalog.tsv is the output. Archived messages can be read by ID.")


def schema_text():
    return json.dumps({"schemas": SCHEMAS, "parallel_safe": sorted(ToolRegistry.parallel_safe)},
                      ensure_ascii=False, indent=2)


def expected(stage):
    names = set(sum(STAGES[:stage], []))
    rows = []
    for entry in SCHEMAS:
        tool = entry["function"]
        name = tool["name"]
        if name in names:
            params = tool["parameters"]
            rows.append("\t".join([name, ",".join(params["required"]) or "~",
                                   str(len(params["properties"])), "P" if name in ToolRegistry.parallel_safe else "S"]))
    return "\n".join(sorted(rows)) + "\n"


def verify(path, stage):
    actual = path.read_bytes() if path.exists() else b""
    target = expected(stage).encode()
    if actual == target:
        return True, "PASS"
    return False, "FAIL: check cumulative rows, values, ordering and file format."


def emit(path, record):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


class Relay(ChatClient):
    def complete(self, messages, tools=None, **kwargs):
        started = time.monotonic()
        response = super().complete(messages, tools, **kwargs)
        usage = response.get("usage") or {}
        emit(self.trace, dict(event="request", compact="compaction_limit" in kwargs,
                              seconds=round(time.monotonic()-started, 3), usage=usage,
                              returned_model=response.get("model")))
        return response


class BenchTools:
    parallel_safe = set()
    schemas = [
        _schema("read_file", "Read schema.json or the current catalog.tsv.",
                {"path": {"type": "string"}}, ["path"]),
        _schema("write_catalog", "Replace catalog.tsv with the supplied complete TSV.",
                {"content": {"type": "string"}}, ["content"]),
        _schema("run_command", "Run the project's verification command: verify.",
                {"command": {"type": "string"}}, ["command"]),
        next(s for s in SCHEMAS if s["function"]["name"] == "read_history"),
    ]

    def __init__(self, path, trace, session):
        self.path, self.trace, self.session = path, trace, session
        self.history_reader = ToolRegistry(path.parent, SimpleNamespace(), None, session.redact)
        self.history_reader.bind_session(session)

    def execute(self, name, args):
        if name == "read_file" and args.get("path") in {"schema.json", "catalog.tsv"}:
            key = args["path"]
            content = schema_text() if key == "schema.json" else self.path.read_text(encoding="utf-8")
            result = {"ok": True, "content": content}
        elif name == "write_catalog" and isinstance(args.get("content"), str):
            key = self.path.name
            self.path.write_bytes(args["content"].encode())
            result = {"ok": True}
        elif name == "run_command" and args.get("command", "").strip() == "verify":
            key = "verify"
            check = subprocess.run([sys.executable, "-m", "scripts.benchmark_luna", "--verify",
                                    str(self.path), str(self.stage)], cwd=ROOT, capture_output=True, text=True)
            result = {"ok": check.returncode == 0, "output": check.stdout.strip(), "exit_code": check.returncode}
        elif name == "read_history":
            key = str(args.get("id"))
            result = self.history_reader.execute(name, args)
        else:
            key, result = "invalid", {"ok": False, "error": "Unsupported benchmark operation"}
        revision = hashlib.sha256(self.path.read_bytes()).hexdigest()[:12]
        emit(self.trace, dict(event="tool", stage=self.stage, name=name, key=key,
                              revision=revision, ok=result["ok"]))
        return result


class BenchmarkAgent(Agent):
    def compact(self, force=False):
        if self.mode == "C" and self.boundary:
            self.boundary = False
            return super().compact(force=True)
        return False

    def request_messages(self, *args, **kwargs):
        messages = super().request_messages(*args, **kwargs)
        if self.mode != "B":
            return messages
        groups = []
        for msg in messages[len(self.fixed):]:
            if msg["role"] != "tool":
                groups.append([])
            groups[-1].append(msg)
        tail = []
        for group in reversed(groups):
            if self._request_size([*self.fixed, *group, *tail]) > 20000:
                break
            tail = group + tail
        return self.fixed + tail


def seed(session, stage):
    for n, filename in enumerate(EVIDENCE[stage-1]):
        call_id = f"prior_{stage}_{n}"
        call = {"id": call_id, "type": "function", "function": {"name": "read_file",
                "arguments": json.dumps({"path": filename})}}
        session.append({"role": "assistant", "content": None, "tool_calls": [call]})
        session.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps({
            "ok": True, "content": (ROOT / filename).read_text(encoding="utf-8")}, ensure_ascii=False)})


def run(mode, output):
    folder = output / mode
    folder.mkdir(parents=True, exist_ok=False)
    trace = folder / "events.jsonl"
    path = folder / "catalog.tsv"
    path.touch()
    config = Preferences().config(provider="openai", model="gpt-6-luna", timeout=90)
    client = Relay(config, load_saved_api_key(config, ROOT))
    client.trace = trace
    session = Session(folder, config.provider, config.model, save=False)
    tools = BenchTools(path, trace, session)
    ui = Mock(take_pending_inputs=Mock(return_value=[]))
    agent = BenchmarkAgent(client, session, tools, [{"role": "system", "content": SYSTEM}], ui, max_rounds=9)
    agent.mode = mode
    session.append({"role": "user", "content": SPEC})
    for stage, names in enumerate(STAGES, 1):
        tools.stage = stage
        agent.boundary = stage > 1
        seed(session, stage)
        started = time.monotonic()
        done = agent.run(f"Stage {stage}. Add these tools to catalog.tsv: {', '.join(names)}. Finish this stage.")
        passed, _ = verify(path, stage)
        answer = session.messages[-1].get("content") or ""
        result = dict(event="stage", stage=stage, passed=passed, final=done,
                      chinese=any("\u4e00" <= c <= "\u9fff" for c in answer),
                      fallback=session.data.get("context_failure", False),
                      seconds=round(time.monotonic()-started, 3))
        emit(trace, result)
        print(mode, result, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("modes", nargs="*")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", nargs=2)
    options = parser.parse_args()
    if options.verify:
        file, number = options.verify
        passed, text = verify(Path(file), int(number))
        print(text)
        raise SystemExit(0 if passed else 1)
    if not options.output or not options.modes or set(options.modes) - {"A", "B", "C"}:
        parser.error("supply A, B and/or C and --output")
    for mode in options.modes:
        run(mode, options.output)
