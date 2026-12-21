"""Terminal-only, opt-in requirements interview. Only the confirmed dialogue goes to the task."""
import json
from contextlib import ExitStack

from .core import Agent
from .processes import ProcessManager
from .prompts import instruction
from .sessions import Session
from .tool_errors import ToolError
from .tools import ToolRegistry


class InvestigationTools(ToolRegistry):
    allowed = frozenset({"list_directory", "find_files", "search_text", "read_file", "list_symbols"})

    def permitted(self, name):
        return name in self.allowed and super().permitted(name)

    def _virtual_compact_log(self, read_only):
        raise ToolError("Only workspace files are available during clarification.", "PATH_DENIED")

    def _rg_context(self):
        return None  # Route search through the same hard-link check as direct reads.

    def _read(self, path):
        if path.exists() and path.stat().st_nlink > 1:
            raise ToolError("Cannot inspect hard-linked files during clarification.", "PATH_DENIED")
        return super()._read(path)


def _one_field(pairs):
    if len(pairs) != 1 or pairs[0][0] != "question":
        raise ValueError("Expected just the question field")
    return dict(pairs)


def _question(text, answers):
    data = json.loads(text, object_pairs_hook=_one_field)
    if not isinstance(data, dict):
        raise ValueError("Expected a question object")
    question = data["question"]
    if question is None:
        return None
    if not isinstance(question, str) or not question.strip() or len(question) > 600:
        raise ValueError("Expected a short question")
    question = " ".join(question.split())
    if any(q.casefold() == question.casefold() for q, _ in answers):
        raise ValueError("Already answered")
    return question


def _plan(agent, request, answers):
    for attempt in range(2):
        if not agent.run(request, interactive=False):
            raise ValueError("只读调查未完成，未开始执行任务。")
        try:
            return _question(agent.session.messages[-1]["content"], answers)
        except ValueError:
            if attempt:
                raise ValueError("澄清回复无效或重复，已停止，未开始执行任务。") from None
            request = ('Correct the reply once, without tools. Return only {"question":null} '
                       'if ready, or a single new question in the same field (1–600 characters).')
            agent.max_rounds = 1


def _context(app):
    recent = [m for m in app.session.active_messages() if m["role"] in ("user", "assistant")
              and m.get("content") and not m.get("tool_calls")]
    return [{"role": m["role"], "content": m["content"][:4000]} for m in recent[-8:]]


def _investigate(app, request, answers):
    from .web import BrowserUI

    with ExitStack() as stack:
        ui = BrowserUI("read-only")
        ui.redact = app.redact
        stack.callback(ui.close)
        session = Session(app.workspace, app.config.provider, app.config.model, save=False, redact=app.redact)
        stack.callback(session.close)
        manager = ProcessManager(app.workspace, ui.approve, app.redact)
        stack.callback(manager.close)
        tools = InvestigationTools(app.workspace, manager, ui.approve, app.redact, lambda: "read-only")
        tools.profile = app.agent.tools.profile
        fixed = [*app.agent.fixed, {"role": "system", "content": instruction("clarify")}]
        agent = Agent(app.agent.client, session, tools, fixed, ui, app.args.max_rounds,
                      app.args.context_chars, app.args.context_tokens)
        try:
            return app.ui.run_action(lambda: _plan(agent, request, answers), client=agent.client, processes=manager)
        finally:
            # The shared client already counts network traffic on the parent session.
            _merge_usage(app.session.data["usage"], session.data["usage"])


def _merge_usage(totals, usage):
    for key, value in usage.items():
        if isinstance(value, dict):
            _merge_usage(totals.setdefault(key, {}), value)
        elif isinstance(value, bool):
            totals[key] = totals.get(key, False) or value
        elif isinstance(value, int):
            totals[key] = totals.get(key, 0) + value


def _handoff(prompt, answers):
    if not answers:
        return prompt
    lines = [prompt, "", "澄清记录"]
    for i, (question, reply) in enumerate(answers, 1):
        lines.append(f"助手提问 {i}  " + json.dumps(question, ensure_ascii=False))
        lines.append(f"我的答复 {i}  " + json.dumps(reply, ensure_ascii=False))
    lines.append("按原任务范围与审批要求执行。提问中的假设需经答复确认，未决高风险操作暂停。")
    return "\n".join(lines)


def clarify_task(app, prompt):
    if app.pending_images:
        raise ValueError("澄清仅支持文本和工作区文件，待发附件已保留。")
    limit = app.args.max_questions
    app.ui.notice(f"需求澄清 · 只读调查，最多提问 {limit} 次。空答或 /stop 取消本次任务。")
    answers = []
    context = _context(app)
    for i in range(limit):
        request = dict(task=app.redact(prompt), previous_context=context, answers=answers, remaining=limit-i)
        question = _investigate(app, json.dumps(request, ensure_ascii=False), answers)
        if question is None:
            break
        question = app.redact(question)
        app.ui.notice(f"问题 {i+1}/{limit}  {question}")
        reply = app.ui.ask("答复")
        if not reply or reply in ("/stop", "/quit", "/exit"):
            app.ui.notice("已取消，本次任务未执行。")
            return None
        answers.append((question, app.redact(reply)))
    app.ui.notice(f"澄清结束，已回答 {len(answers)} 个问题。")
    return _handoff(prompt, answers)
