"""Offline comparison of request payloads for the same edit-and-verify task."""

import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock

from miniagent.budget import estimate_tokens
from miniagent.context import fixed_messages
from miniagent.core import Agent
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry


class ScriptedBuildTask:
    config = SimpleNamespace(model="offline")

    def __init__(self, old_text, new_text, command, optimized, manager, start_verification):
        self.old_text = old_text
        self.new_text = new_text
        self.command = command
        self.optimized = optimized
        self.manager = manager
        self.start_verification = start_verification
        self.requests = 0
        self.input_tokens = 0
        self.tool_result_tokens = 0
        self.seen_results = set()
        self.found = set()
        self.verified = False
        self.log = ""

    def calls(self, *calls):
        tool_calls = [
            {"id": f"call-{self.requests:02d}-{index}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(args)}}
            for index, (name, args) in enumerate(calls)
        ]
        return {"choices": [{"message": {"role": "assistant", "tool_calls": tool_calls},
                             "finish_reason": "tool_calls"}]}

    def complete(self, messages, tools=None, on_text=None, stream=True, on_tool=None, *,
                 on_summary=None, on_reasoning=None, on_thinking=None):
        self.requests += 1
        self.input_tokens += estimate_tokens([*messages, tools])
        for item in messages:
            if item["role"] == "tool" and item["tool_call_id"] not in self.seen_results:
                self.tool_result_tokens += estimate_tokens(item["content"])
                self.seen_results.add(item["tool_call_id"])

        options = {"path": "sample.py", "context_lines": 2}
        if self.requests == 1:
            if self.optimized:
                return self.calls(("search_text", {"queries": ["old_result", "result_tag"], **options}))
            return self.calls(("search_text", {"query": "old_result", **options}),
                              ("search_text", {"query": "result_tag", **options}))
        if self.requests == 2:
            for item in messages:
                if item["role"] != "tool":
                    continue
                for match in json.loads(item["content"])["matches"]:
                    self.found.update(number for number, _ in
                                      (match["lines"] if self.optimized else [(match["line"], match["text"])]))
            assert self.found == {1, 2}
            return self.calls(("read_file", {"path": "sample.py", "limit": 50}))
        result = json.loads(messages[-1]["content"])
        assert result["ok"], result
        if self.requests == 3:
            assert "1: def old_result():" in result["content"]
            return self.calls(("edit_file", {"path": "sample.py",
                                             "edits": [{"old_text": self.old_text, "new_text": self.new_text}]}))
        if self.requests == 4:
            assert result["changed"] and result["files"] == [{"path": "sample.py"}]
            return self.calls(("run_command", {"command": self.command, "yield_time_ms": 0,
                                                "max_output_bytes": 4096}))
        if self.requests == 5:
            # Finish between launch and first poll in both runs so scheduling
            # cannot split a log page and skew the request count.
            assert not result["complete"]
            self.start_verification.touch()
            assert self.manager._jobs[result["job_id"]].done.wait(10)
        self.log += result["output"]
        if result["complete"] and "BUILD OK" in self.log:
            assert result["exit_code"] == 0
            self.verified = True
            return {"choices": [{"message": {"role": "assistant", "phase": "final_answer",
                                             "content": "Edit and verification complete."},
                                 "finish_reason": "stop"}]}
        poll = {"job_id": result["job_id"], "wait_ms": 5000, "max_output_bytes": 4096}
        if self.optimized:
            poll.update(output_mode="tail", wait_for_completion=True)
        else:
            poll["offset"] = result["next_offset"]
        return self.calls(("poll_command", poll))


def main():
    with tempfile.TemporaryDirectory(prefix="miniagent-bench-") as directory:
        workspace = Path(directory).resolve()
        old_text = ("def old_result():\n    # result_tag\n"
                    + "".join(f"    # verification comment {number:02d}\n" for number in range(40))
                    + "    return 0\n")
        new_text = old_text.replace("return 0", "return 7").replace("verification", "verified")
        (workspace / "sample.py").write_text(old_text, encoding="utf-8")
        (workspace / "verify.py").write_text(
            "from sample import old_result\nfrom pathlib import Path\nimport time\n"
            "while not Path('.verify-start').exists():\n    time.sleep(0.01)\n"
            "assert old_result() == 7\nprint('log ' * 5000)\nprint('BUILD OK')\n", encoding="utf-8")
        redactor = Redactor()
        ui = Mock(take_pending_inputs=Mock(return_value=[]), approve=Mock(return_value=True))
        session = Session(workspace, "deepseek", "offline", save=False, redact=redactor)
        with ProcessManager(workspace, ui.approve, redactor) as manager:
            tools = ToolRegistry(workspace, manager, ui.approve, redactor)
            optimized = any("queries" in schema["function"]["parameters"]["properties"]
                            for schema in tools.schemas if schema["function"]["name"] == "search_text")
            args = [sys.executable, "verify.py"]
            if Path(manager.shell).stem.lower() in {"powershell", "pwsh"}:
                command = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
            else:
                command = subprocess.list2cmdline(args) if sys.platform == "win32" else shlex.join(args)
            client = ScriptedBuildTask(old_text, new_text, command, optimized, manager, workspace / ".verify-start")
            agent = Agent(client, session, tools, fixed_messages(workspace), ui)
            done = agent.run("Find old_result and result_tag, apply the requested edit, then verify it.")
        complete = done and client.verified and (workspace / "sample.py").read_text(encoding="utf-8") == new_text
        print(json.dumps({"estimated_input_tokens": client.input_tokens, "api_requests": client.requests,
                          "estimated_tool_result_tokens": client.tool_result_tokens, "task_complete": complete}))
        return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
