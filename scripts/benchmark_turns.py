"""Live DeepSeek Flash benchmark on synthetic files. Uses the saved key and paid requests."""

import json
import shlex
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent.api import ChatClient
from miniagent.config import Config, load_saved_api_key
from miniagent.context import fixed_messages
from miniagent.core import Agent
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry

EXPECTED = {"pages.txt": "page_size=50", "limits.txt": "retry_limit=3"}
CHECK = ("import pathlib,time; time.sleep(.05); "
         f"bad=[k for k,v in {EXPECTED!r}.items() if pathlib.Path(k).read_text()!=v]; "
         "print(bad or 'passed'); raise SystemExit(bool(bad))")


class FixtureTools(ToolRegistry):
    allowed = {"read_file", "search_text", "replace_text", "run_command"}

    @property
    def schemas(self):
        return [s for s in super().schemas if s["function"]["name"] in self.allowed]

    def execute(self, name, arguments):
        if name == "poll_command":
            return super().execute(name, arguments)
        # Never pass model-provided command text to the shell.
        if name == "run_command" and arguments.get("command") == "verify":
            return super().execute(name, {"command": shlex.join([sys.executable, "-I", "-c", CHECK])})
        if name in self.allowed - {"run_command"} and isinstance(arguments.get("path", "."), str) and (
                arguments.get("path", ".") in EXPECTED or
                name == "search_text" and arguments.get("path", ".") == "."):
            return super().execute(name, arguments)
        return {"ok": False, "error": "Only fixture files and the literal command verify are available."}


def main():
    if sys.platform == "win32":
        raise SystemExit("This benchmark uses POSIX shell quoting.")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        config = Config(model="deepseek-flash", timeout=45, max_retries=0)
        key = load_saved_api_key(config, root)
        if not key:
            raise SystemExit("Saved DeepSeek key unavailable")
        redact = Redactor(key)
        session = Session(root, config.provider, config.model, redact=redact, save=False)
        manager = ProcessManager(root, lambda *args: True, redact)
        tools = FixtureTools(root, manager, lambda *args: True, redact)
        ui = Mock(editor=None, take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))
        agent = Agent(ChatClient(config, key), session, tools, fixed_messages(root), ui, max_rounds=9)
        initial = {k: v.split("=")[0] + "=0" for k, v in EXPECTED.items()}
        for name, value in initial.items():
            (root / name).write_text(value, encoding="utf-8")
        prompts = [
            "Search for page_size and retry_limit together, then read both matching files. "
            "Report both current values as key=value. Do not edit or run commands.",
            "Run the literal command verify once to diagnose. Fix page_size to 50 and retry_limit to 3 "
            "using replace_text, preserving file formatting. Run verify again. Reply with PASSED on success.",
        ]
        try:
            for index, prompt in enumerate(prompts):
                start = len(session.messages)
                previous = session.data["usage"].copy()
                before = time.monotonic()
                with patch("miniagent.core.INTERACTIVE_WAIT_MS", 10):
                    done = agent.run(prompt, interactive=True)
                duration = time.monotonic() - before
                calls = agent.tool_statistics()
                ids = [c["id"] for m in session.messages[start:] for c in m.get("tool_calls", [])]
                names = Counter(calls[i]["name"] for i in ids)
                reply = session.messages[-1].get("content") or ""
                values = {k: (root / k).read_text(encoding="utf-8") for k in EXPECTED}
                results = [json.loads(m["content"]) for m in session.messages[start:] if m["role"] == "tool"]
                if index == 0:
                    reads = {r.get("path") for r in results if r.get("ok") and "content" in r}
                    passed = (any(r.get("matches") for r in results) and reads == set(initial) and
                              len(ids) == names["search_text"] + names["read_file"] and
                              values == initial and all(v in reply for v in initial.values()))
                else:
                    checks = [r["exit_code"] for r in results if r.get("complete")]
                    passed = values == EXPECTED and "PASSED" in reply and checks == [1, 0]
                counts = {k: session.data["usage"].get(k, 0) - previous.get(k, 0)
                          for k in ("prompt", "completion", "cached", "reasoning")}
                row = session.data.get("turn_usage", {}).get(str(start))
                if row:
                    assert all(row.get(k, 0) == v for k, v in counts.items())
                print(json.dumps(dict(task=index + 1, passed=bool(done and passed), seconds=round(duration, 2),
                                      calls=names, automatic=sum(i.startswith("runtime_") for i in ids),
                                      repeats=sum(bool(calls[i].get("repeat")) for i in ids) if row else None,
                                      usage=row or counts)), flush=True)
                if not done or not passed:
                    raise SystemExit("Fixture check failed")
        finally:
            manager.close()
            session.close()


if __name__ == "__main__":
    main()
