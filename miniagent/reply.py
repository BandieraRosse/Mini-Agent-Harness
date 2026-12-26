"""Display a provisional response and reconcile it after validation."""

from .messages import MessageDisplay, classify
from .sessions import now
from .transport import APIError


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
