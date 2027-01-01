"""Display a provisional response and reconcile it after validation."""

from . import goals, images, performance, retry
from .activity import phase
from .budget import request_size
from .live_action import before_request, model_pending
from .messages import MessageDisplay, classify, unapplied_marker
from .prompts import instruction
from .sessions import now
from .transport import APIError, OutputLimitError


def failure_diagnostic(session, error, stage):
    detail = "Provider returned an error" if getattr(error, "provider_error", False) else str(error)
    return session.redact.value({
        'session_id': session.data['id'], 'stage': stage,
        'provider': session.data['provider'], 'model': session.data['model'],
        'error_type': type(error).__name__, 'time': now(),
        'request_id': getattr(error, 'request_id', None), 'http_status': getattr(error, 'status', None),
        'error': session.redact(' '.join(detail.split()))[:1000],
        **({'stream_started': True} if getattr(error, 'stream_started', False) else {}),
        **({'transport': 'chat/sse', 'stream': error.stream} if hasattr(error, 'stream') else {}),
    })


def validate_reply(choice, history):
    if choice.get("finish_reason") not in ("stop", "tool_calls"):
        raise APIError("Incomplete model response; no tools executed")
    message = classify(choice["message"], choice.get("end_turn"))
    calls = message.get("tool_calls") or []
    phase = message.get("phase")
    if bool(calls) != (choice["finish_reason"] == "tool_calls"):
        raise APIError("Tool calls do not match the completion finish reason")
    # Keep an absent phase absent in history. Only a complete, nonempty
    # reply can reach the same completion checks as an explicit answer.
    final = not calls and phase != "commentary"
    if final and not any((message.get(key) or "").strip() for key in ("content", "refusal")):
        raise APIError("Model returned an empty answer")
    return message, calls, final, _check_call_ids(calls, history)


def _check_call_ids(calls, history):
    ids = [call.get("id") for call in calls]
    previous_ids = {call["id"] for item in history for call in item.get("tool_calls", [])}
    if len(ids) != len(set(ids)) or any(not item or item in previous_ids for item in ids):
        raise APIError("Duplicate/missing tool call IDs; no tools executed")
    return ids


def _preview_enabled(ui):
    return ui.editor is not None or getattr(ui, "preview", False) is True


def thought(message, mode):
    if mode == "off":
        return None, False
    if mode != "summary" and message.get("reasoning_content") and message.get("deepseek_thinking") is not False:
        return message["reasoning_content"], True
    return message.get("reasoning_summary"), False


def continuation_prompt(agent, message):
    if message.get("completion_deferred"):
        return goals.continuation(agent.session)
    if getattr(agent.client.config, "uses_responses", False):
        return instruction("native_continue")
    marker = unapplied_marker(message)
    return instruction("phase_conflict").format(marker=marker) if marker else instruction("continue")


def _review_request(agent, messages, tail):
    config = agent.client.config

    def fits(prefix):
        preview, media = images.preview(prefix, agent.session, config, agent.vision, include_pending=False)
        size = request_size([*preview, *tail], [], config, chars=agent.context_chars is not None)
        return size + media[0] <= agent.input_budget

    if not fits(messages):
        messages = agent.request_messages(budget=agent.input_budget - agent._size(tail))
        if not fits(messages):
            raise goals.GoalPause("目标复核上下文过长，已暂停。请压缩上下文后恢复。")
    request = images.auxiliary(messages, agent.session, config, agent.vision)
    return [*request, *tail]


def _request_changed(agent):
    return agent._has_followup() or model_pending(agent.ui)


def _send_review(agent, messages, tail):
    # The draft isn't committed yet: never drain /compact or other session edits here.
    while not agent._has_followup():
        before_request(agent.ui, model_only=True)
        request = _review_request(agent, messages, tail)
        with retry.watch_input(lambda: _request_changed(agent)):
            try:
                return performance.complete(agent.session, agent.client, 'review', request, [])
            except retry.Superseded:
                agent.ui.check_cancelled()
            except OutputLimitError as error:
                raise goals.GoalPause("目标复核输出超限，已暂停。") from error
    return None


def review_goal(agent, goal, messages, draft):
    """One private, tool-free decision. Never dispatch or replay the review output."""
    goal["evidence"] = ""
    if agent._has_followup():
        return None
    session = agent.session
    elapsed = goals.elapsed_ms(session, goal) // 1000
    prompt = f'{goals.REVIEW}\nActive goal time at this draft: {elapsed}s (includes retry waits, excludes pauses).'
    tail = [session.redact.value(draft), {"role": "user", "content": prompt}]
    with phase(agent.ui, '正在复核目标'):
        response = _send_review(agent, messages, tail)
    if response is None:
        return None
    session.record_usage(response.get("usage"))
    agent.ui.check_cancelled()
    if agent._has_followup():
        return None
    verdict, _, final, _ = validate_reply(response["choices"][0], session.messages)
    if not final or verdict.get("refusal"):
        raise goals.GoalPause("目标复核未返回有效判断，已暂停。")
    status, reason = goals.decision(verdict.get("content"))
    goal['reviews'] = goal.get('reviews', 0) + 1
    if status == 'continue':
        goal['continues'] = goal.get('continues', 0) + 1
    goal["evidence"] = session.redact(reason)[:300]
    label = "继续" if status == "continue" else goals.STATUSES[status]
    agent.ui.notice(f"目标复核 · {label}：{goal['evidence']}")
    return None if status == "continue" else status


class ReplyGuard:
    """Bound non-working loops without treating three different updates as a stall."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.last = None
        self.repeats = self.administrative = self.total = 0

    def stalled(self, message, final):
        calls = message.get("tool_calls") or []
        # A reviewed draft is a decision boundary, not another plan or progress note.
        if final or message.get('completion_deferred') or any(c["function"]["name"] != "update_plan" for c in calls):
            self.reset()
            return False
        text = (message.get("content") or "").strip()
        self.repeats = self.repeats + 1 if text == self.last else 1
        self.last = text
        self.total += 1
        if calls:
            self.administrative += 1
        return self.repeats >= 3 or self.administrative >= 3 or self.total >= 8


def request_work(agent, followup, guard, deferred):
    """Retry only the uncommitted request; queued changes invalidate its frozen body."""
    while True:
        followup, messages = agent._prepare_context(followup)
        if model_pending(agent.ui):
            continue  # Rebuild a projection sized while the model was changing.
        if followup:
            guard.reset()
        display = ReplyDisplay(agent.ui, agent.client.config, deferred)
        callbacks = display.callbacks()
        if agent.phase_diagnostics:
            callbacks['phase_diagnostics'] = True
        schemas = agent.tools.schemas
        with retry.watch_input(lambda: _request_changed(agent), display.discard_attempt):
            try:
                result = agent._send_work(messages, schemas, callbacks)
                return display, messages, schemas, result
            except retry.Superseded:
                agent.ui.end_request()
        agent.ui.check_cancelled()
        followup = agent._append_pending_inputs()


class ReplyDisplay:
    def __init__(self, ui, config, pending_jobs):
        self.ui = ui
        self.native = getattr(config, "uses_responses", False)
        self.mode = getattr(config, "thinking_display", "auto")
        self.preview = self.native and _preview_enabled(ui) and not pending_jobs
        self.display = MessageDisplay(ui.stream, stream_final=not pending_jobs)

    def callbacks(self):
        self.ui.begin_request()
        text = self.ui.stream if self.preview else None
        callbacks = dict(on_text=text if self.native else self.display.feed,
                         on_thinking=self.ui.set_thinking, on_summary=self.ui.summary_delta if self.mode != "off" else None,
                         on_tool=self.ui.tool_stream)
        if self.mode in ("auto", "full"):
            callbacks["on_reasoning"] = self.ui.reasoning_delta
        return callbacks

    def discard_attempt(self):
        self.display.reset()
        self.ui.discard_attempt()

    def finish_summary(self, message, ids):
        self.ui.discard_tool_stream(keep_ids=ids)
        summary, full = thought(message, self.mode)
        if summary:
            duration = self.ui.finish_summary(summary, full=full)
            if type(duration) in (int, float):
                message["summary_seconds"] = duration
        else:
            self.ui.finish_summary()
        seconds = self.ui.end_request()
        if message.get("content") and type(seconds) in (int, float):
            message["reply_seconds"] = seconds

    def reconcile(self, message, admitted):
        # Native search cards and their lead-in text precede the answer.
        if self.preview:
            content = message.get("content") or message.get("refusal")
            self.ui.reconcile_preview(content if admitted else None)
            self._search(message)
        else:
            self._search(message)
            self.display.finish(message, admitted=admitted)
            self.ui.end_stream()

    def _search(self, message):
        notes = message.get("search_notes")
        if hasattr(self.ui, "search_record"):
            if "native_search" in message:
                self.ui.search_record(message)
            elif notes or message.get("search_lead"):
                self.ui.search_record(notes or [], lead=message.get("search_lead"))
        else:
            for note in notes or ():
                self.ui.notice(note)


def discard_reply(ui, config, interrupted):
    if interrupted:
        ui.finish_summary(interrupted=True)
        ui.end_request()
    ui.discard_tool_stream(interrupted=True)
    if interrupted:
        ui.end_stream(interrupted=True)
    elif getattr(config, "uses_responses", False) and _preview_enabled(ui):
        ui.reconcile_preview(None)
    else:
        ui.end_stream()
