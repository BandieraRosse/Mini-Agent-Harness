"""Explicit assistant phases, independent of tool presence or prose wording.

Chat Completions has no portable end-turn field. Prefixes provide a transport
fallback; adapters may also supply native phase/end_turn metadata.
"""

import re

PHASES = ("commentary", "final_answer")
MARKERS = {f"[{phase}]": phase for phase in PHASES}
PHASE_UNCONFIRMED_NOTICE = "回复阶段未确认。"
PHASE_CONFIRMED_NOTICE = "上一条回复的阶段已确认。"
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def _prose_lines(content):
    """Yield line offsets and prose, excluding fenced and indented code."""
    fence = None
    offset = 0
    for line in content.splitlines(keepends=True):
        match = FENCE.fullmatch(line.rstrip("\r\n"))
        if match:
            run, suffix = match.groups()
            if fence is None and (run[0] == "~" or "`" not in suffix):
                fence = run
            elif fence and run[0] == fence[0] and len(run) >= len(fence) and not suffix.strip():
                fence = None
        elif fence is None and not line.startswith(("    ", "\t")):
            yield offset, line
        offset += len(line)


def unapplied_marker(message):
    """A phase marker mentioned in the body that did not define this message's phase."""
    content, phase = message.get("content"), message.get("phase")
    if not isinstance(content, str) or phase is None:
        return None
    for marker, marked_phase in MARKERS.items():
        if marked_phase != phase and any(marker in line for _, line in _prose_lines(content)):
            return marker
    return None


def classify(message, end_turn=None):
    message = dict(message)
    native_phase = phase = message.get("phase")
    if phase is not None and phase not in PHASES:
        raise ValueError("Invalid assistant phase")
    if end_turn is not None and type(end_turn) is not bool:
        raise ValueError("Invalid end_turn signal")
    content = message.get("content")
    # Responses uses native metadata. Bracketed examples there are ordinary text.
    chat = "responses_items" not in message
    if chat and isinstance(content, str):
        candidate = content.lstrip()
        for marker, marked_phase in MARKERS.items():
            if candidate.startswith(marker):
                if phase is not None and phase != marked_phase:
                    raise ValueError("Conflicting assistant phases")
                phase = marked_phase
                message["content"] = candidate[len(marker):].lstrip("\r\n ")
                break
    # Some models append the terminal marker as its own line instead of starting the
    # message with it. Native metadata stays authoritative; without it, a marker that
    # begins a non-fenced line defines the phase so the turn cannot loop.
    if (chat and phase != "final_answer" and native_phase is None
            and end_turn is None and not message.get("tool_calls")):
        body = message.get("content") or ""
        marker = "[final_answer]"
        for offset, line in _prose_lines(body):
            if line.lstrip().startswith(marker):
                tail = body[offset + line.index(marker) + len(marker):].lstrip("\r\n ")
                if tail.strip():
                    message["content"] = (body[:offset] + tail).strip("\r\n ")
                    phase = "final_answer"
                break
    if end_turn is False:
        if phase == "final_answer":
            raise ValueError("Final answer conflicts with end_turn=false")
        phase = "commentary"
    elif end_turn is True:
        if phase == "commentary":
            raise ValueError("Commentary conflicts with end_turn=true")
        phase = "final_answer"
    if message.get("tool_calls"):
        if phase == "final_answer":
            raise ValueError("A final answer cannot contain executable tool calls")
        phase = "commentary"
    if message.get("refusal") and phase is None:
        phase = "final_answer"
    if phase is not None:
        message["phase"] = phase
    return message


class MessageDisplay:
    """Hide phase prefixes and stream text when the completion gate allows it."""

    def __init__(self, emit, *, stream_final=False):
        self.emit = emit
        self.stream_final = stream_final
        self.reset()

    def reset(self):
        self.pending = ""
        self.started = False
        self.trim = False

    def feed(self, text):
        if self.started:
            if self.trim:
                text = text.lstrip("\r\n ")
                self.trim = not bool(text)
            self.emit(text)
            return
        self.pending += text
        candidate = self.pending.lstrip()
        for marker, phase in MARKERS.items():
            if candidate.startswith(marker):
                if phase == 'final_answer' and not self.stream_final:
                    return
                self.started = True
                body = candidate[len(marker):].lstrip("\r\n ")
                self.trim = not bool(body)
                self.emit(body)
                self.pending = ""
                return
        # Untagged text stays buffered until the response has been validated.

    def finish(self, message, *, admitted=True):
        if admitted and not self.started:
            content = message.get("content") or message.get("refusal")
            if content:
                self.emit(content)
