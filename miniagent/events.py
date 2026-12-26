"""Opt-in JSON Lines for one-shot tasks. Observe new, persisted messages only."""
from __future__ import annotations

from contextlib import redirect_stdout
import json
import sys


def validate(parser, args):
    if not getattr(args, "json", False):
        return
    if not (args.goal or args.prompt or args.task) or any((
        args.view, args.manager, args.list_sessions, args.list_workspaces, args.list_skills,
    )):
        parser.error("--json requires a one-shot task or goal")


def run(args, application):
    args.plain = True
    args.events = Events(sys.stdout)
    # Keep human-readable progress and approval prompts on the diagnostic stream.
    with redirect_stdout(sys.stderr):
        code = application(args, None)
    args.events.finish(code)
    return code


class Events:
    def __init__(self, stream):
        self.stream = stream
        self.session = None
        self.is_goal = False
        self.start_index = 0

    def emit(self, kind, **fields):
        # ASCII escaping also works in redirected Windows consoles without UTF-8.
        line = json.dumps({"type": kind, **fields}, ensure_ascii=True, separators=(",", ":"))
        print(line, file=self.stream, flush=True)

    def start(self, session, is_goal):
        self.session = session
        self.start_index = len(session.messages)
        self.is_goal = is_goal
        self.emit("run.started", session_id=session.data["id"] if session.enabled else None, goal=is_goal)
        session.on_message = self.on_message

    def _progress(self):
        if not self.is_goal or not self.session or len(self.session.messages) <= self.start_index:
            return {}
        goal = self.session.data.get("goal")
        if not goal:
            return {}
        # Include earlier runs and compression without exposing the command or objective.
        return {"goal_progress": {
            "used_tokens": goal["used"], "usage_missing": bool(goal.get("missing")),
            "token_limit": goal.get("tokens"), "deadline_unix": goal.get("until"),
            "check_passed": goal.get("passed", False) if goal.get("check") else None,
        }}

    def on_message(self, _prompt):
        session = self.session
        message = session.messages[-1]
        index = len(session.messages)
        if message["role"] == "assistant":
            usage = session.data.get("message_usage", {}).get(str(index - 1))
            if usage is not None:
                self.emit("model.response", index=index, usage=usage,
                          deferred=bool(message.get("completion_deferred")), **self._progress())
            for call in message.get("tool_calls") or ():
                self.emit("tool.requested", index=index, call_id=call["id"], name=call["function"]["name"])
        elif message["role"] == "tool":
            result = json.loads(message["content"])
            self.emit("tool.result", index=index, call_id=message["tool_call_id"],
                      ok=result.get("ok"), error_code=result.get("error_code"),
                      duration_ms=message.get("tool_ms"), complete=result.get("complete"),
                      exit_code=result.get("exit_code"))

    def finish(self, code):
        status, answer = "error", None
        session = self.session
        if session and len(session.messages) > self.start_index:
            state = session.data["status"]
            last = session.messages[-1]
            if state == "complete" and last["role"] == "assistant" and not last.get("completion_deferred"):
                answer = last.get("content") or last.get("refusal")
            if state in {"limit", "stalled", "interrupted", "awaiting_model", "complete"}:
                status = state
            if self.is_goal and (goal := session.data.get("goal")):
                status = goal["status"]
        if code == 130:
            status = "interrupted"
        if status == "complete" and code:
            status, answer = "error", None
        self.emit("run.finished", status=status, exit_code=code, text=answer, **self._progress())
