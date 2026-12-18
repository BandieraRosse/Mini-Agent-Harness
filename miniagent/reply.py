"""Display a provisional response and reconcile it after validation."""

from .messages import MessageDisplay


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
        if self.preview:
            content = message.get("content") or message.get("refusal")
            self.ui.reconcile_preview(content if admitted else None)
        else:
            self.display.finish(message, admitted=admitted)
            self.ui.end_stream()
        for note in message.get("search_notes", ()):
            self.ui.notice(note)


def discard_reply(ui, config, interrupted):
    if interrupted:
        ui.finish_summary(interrupted=True)
        ui.end_request()
    ui.discard_tool_stream(interrupted=True)
    if getattr(config, "uses_responses", False) and _preview_enabled(ui):
        ui.reconcile_preview(None)
    else:
        ui.end_stream()
