"""Chat Completions request mapping and incremental assembly."""
import json

from . import performance
from .images import parts
from .inline_markup import sanitize_for_replay
from .capabilities import replayable
from .protocol import _phase_fields, _validate_completion
from .transport import (APIError, STREAM_NETWORK_ERRORS, STREAM_TAIL_TIMEOUT,
                        _StreamEnded, _events)


CHAT_PHASE_INSTRUCTION = (
    "Start each assistant text message with exactly one marker: [commentary] for progress "
    "or [final_answer] for the terminal reply. Tool calls alone need no text."
)


def _flush_tool_images(clean_messages, pending_images):
    if not pending_images:
        return
    content = [{"type": "text", "text": "Images loaded by the preceding view_image tool call(s)."}]
    for url, detail in pending_images:
        part = {"type": "image_url", "image_url": {"url": url}}
        if detail:
            part["image_url"]["detail"] = "high" if detail == "original" else detail
        content.append(part)
    clean_messages.append({"role": "user", "content": content})
    pending_images.clear()


_STRIP_FIELDS = (
    "tool_image", "tool_audio", "tool_ms", "started_ms", "parallel", "summary_seconds", "reply_seconds", "deepseek_thinking",
    "reasoning_source", "search_notes", "search_lead", "reasoning_summary", "native_search",
    "responses_reasoning", "responses_items", "phase_confirmation", "audio_receipt", "image_receipt",
)


def _clean_message(message, config):
    clean = dict(message)
    tool_image_url = clean.pop("tool_image_url", None)
    tool_image_detail = clean.pop("tool_image_detail", None)
    if urls := clean.pop("input_images", None):
        clean["content"] = parts(clean["content"], urls, responses=False, detail=config.image_detail)
    if "tool_audio_url" in clean:
        raise ValueError("音频工具结果需要 Responses。")
    for field in _STRIP_FIELDS:
        clean.pop(field, None)
    phase = clean.pop("phase", None)
    if clean.pop("phase_missing", False):
        clean["content"] = "Previous reply with unconfirmed phase:\n" + (clean.get("content") or "")
    if clean.pop("completion_deferred", False):
        phase = "commentary"
        clean["content"] = "Unaccepted draft; required checks were still pending:\n" + (clean.get("content") or "")
    if clean.get("role") == "assistant" and isinstance(clean.get("content"), str):
        clean["content"] = sanitize_for_replay(clean["content"])
    if phase and isinstance(clean.get("content"), str):
        clean["content"] = f"[{phase}]\n" + clean["content"]
    if not replay_chat(message, config):
        clean.pop("reasoning_content", None)
    return clean, (tool_image_url, tool_image_detail) if tool_image_url else None


def payload(config, messages, tools, stream):
    clean_messages = []
    pending_tool_images = []
    for message in messages:
        if message.get("role") != "tool":
            _flush_tool_images(clean_messages, pending_tool_images)
        clean, tool_img = _clean_message(message, config)
        clean_messages.append(clean)
        if tool_img is not None:
            pending_tool_images.append(tool_img)
    _flush_tool_images(clean_messages, pending_tool_images)
    if clean_messages and clean_messages[0]["role"] == "system":
        clean_messages[0]["content"] += "\n\n" + CHAT_PHASE_INSTRUCTION
    payload: dict = {"model": config.model, "messages": clean_messages, "stream": stream}
    limit_field = "max_completion_tokens" if config.provider == "openai" else "max_tokens"
    payload[limit_field] = config.max_tokens
    set_effort(config, payload)
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return payload


def replay_chat(message, config):
    return config.provider != "openai" and replayable(message, config)


def set_effort(config, payload):
    if config.reasoning_effort != "auto":
        if config.provider == "deepseek":
            payload["thinking"] = {"type": "disabled" if config.reasoning_effort == "none" else "enabled"}
        if config.provider != "deepseek" or config.reasoning_effort != "none":
            payload["reasoning_effort"] = config.reasoning_effort


def _empty_trailer(choice, finish):
    """Some gateways emit a final null-filled choice before [DONE]."""
    if choice.keys() - {"index", "delta", "finish_reason", "native_finish_reason", "logprobs"}:
        return False
    if choice.get("finish_reason") not in (None, finish) or choice.get("logprobs") is not None:
        return False
    for key, value in choice["delta"].items():
        if key in ("role", "tool_calls"):
            if value is not None:
                return False
        elif key not in ("content", "reasoning_content", "reasoning_summary", "refusal") or value not in (None, ""):
            return False
    return True


def _safe_reason(value):
    known = (None, "", "stop", "STOP", "tool_calls", "length", "max_tokens", "content_filter")
    return value if value in known else "unknown"


def _event_shape(event, chunk):
    choices = chunk.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    choice = choice if isinstance(choice, dict) else {}
    delta = choice.get("delta")
    delta = delta if isinstance(delta, dict) else {}
    known = ("role", "content", "reasoning_content", "reasoning_summary", "refusal", "tool_calls")

    def chars(key):
        return len(delta[key]) if isinstance(delta.get(key), str) else 0

    calls = delta.get("tool_calls")
    index = choice.get("index")
    return {
        "index": index if type(index) is int and 0 <= index < 128 else None,
        "bytes": len(event.encode("utf-8")), "choices": len(choices) if isinstance(choices, list) else None,
        "fields": [key for key in known if key in delta], "field_count": len(delta),
        "finish": _safe_reason(choice.get("finish_reason")), "native": _safe_reason(choice.get("native_finish_reason")),
        "content_chars": chars("content"), "reasoning_chars": chars("reasoning_content") + chars("reasoning_summary"),
        "tool_calls": len(calls) if isinstance(calls, list) else 0,
        "usage": isinstance(chunk.get("usage"), dict), "error": bool(chunk.get("error")),
    }


def stream(client, response, callbacks, progress, phase_fields):
    trace = {"event_count": 0, "received_done": False}
    if phase_fields is not None:
        trace["recent"] = []
    try:
        return _assemble(client, response, callbacks, progress, phase_fields, trace)
    except APIError as error:
        trace["generated"] = progress["generated"]
        error.stream = trace
        raise


def _set_stream_timeout(client, seconds):
    if hasattr(client, "set_stream_timeout"):
        client.set_stream_timeout(seconds)


def _enter_chat_tail(client, activity):
    _set_stream_timeout(client, STREAM_TAIL_TIMEOUT)
    if activity and hasattr(activity, "waiting_tail"):
        activity.waiting_tail()


def _chat_tail_ready(finish, calls, native_finish, content, refusal):
    return (finish == "stop" and not calls and native_finish in (None, "stop")
            and bool("".join(content).strip() or "".join(refusal).strip()))


def _assemble(client, response, callbacks, progress, phase_fields, trace):
    on_text, on_tool = callbacks.text, callbacks.tool
    on_summary, on_thinking, on_reasoning = callbacks.summary, callbacks.thinking, callbacks.reasoning
    content: list[str] = []
    thinking = False
    reasoning: list[str] = []
    summary: list[str] = []
    refusal: list[str] = []
    calls: dict[int, dict] = {}
    finish = native_finish = None
    phase = end_turn = None
    usage: dict = {}

    def events():
        try:
            yield from _events(
                response, terminal_events=('error',), activity=progress.get("activity"),
                on_terminal_line=lambda: _set_stream_timeout(client, 0.05))
        except _StreamEnded as error:
            # Report enough to distinguish pre-output EOF from a lost final
            # marker without logging response text or tool arguments.
            raise _StreamEnded(
                f"{error}; finish_reason={finish if finish in ('stop', 'tool_calls', 'length', 'max_tokens', 'content_filter') else 'missing/unknown'}, "
                f"tool calls={len(calls)}, generated={'yes' if progress['generated'] else 'no'}",
                retryable=True) from None

    def parse_event(event):
        nonlocal usage
        try:
            chunk = json.loads(event)
        except ValueError:
            raise APIError("API stream contains invalid JSON") from None
        if not isinstance(chunk, dict):
            raise APIError("API stream contains an invalid event")
        if "recent" in trace:
            trace["recent"].append(_event_shape(event, chunk))
            del trace["recent"][:-5]
        if chunk.get('error') or chunk.get('type') == 'error':
            raise client.provider_failure(chunk)
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        choices = chunk.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise APIError("API stream contains invalid choices")
        if phase_fields is not None:
            _phase_fields(phase_fields, "event", chunk)
        return choices

    def parse_choice(choice):
        nonlocal phase, end_turn
        if not isinstance(choice, dict) or type(choice.get("index", 0)) is not int or choice.get("index", 0) != 0:
            raise APIError("API stream contains an unexpected choice index")
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise APIError("API stream contains an invalid delta")
        if finish is not None and not _empty_trailer(choice, finish):
            trace["trailing_choice"] = {"delta_fields": len(delta), "has_tool_calls": "tool_calls" in delta,
                                        "conflicting_finish": choice.get("finish_reason") not in (None, finish)}
            raise APIError("API stream continued after its finish reason")
        if delta.get("role") not in (None, "assistant"):
            raise APIError("API stream contains an unexpected role")
        if phase_fields is not None:
            _phase_fields(phase_fields, "choice", choice)
            _phase_fields(phase_fields, "delta", delta)
            _phase_fields(phase_fields, "message", choice.get("message"))
        if delta.get("phase") is not None:
            if phase is not None and phase != delta["phase"]:
                raise APIError("API stream changed assistant phase")
            phase = delta["phase"]
        if choice.get("end_turn") is not None:
            if end_turn is not None and end_turn != choice["end_turn"]:
                raise APIError("API stream changed end_turn signal")
            end_turn = choice["end_turn"]
        return delta

    def append_text(delta):
        nonlocal thinking
        for name, target in (("reasoning_content", reasoning), ("reasoning_summary", summary),
                             ("content", content), ("refusal", refusal)):
            part = delta.get(name)
            if part is not None and not isinstance(part, str):
                raise APIError("API stream contains non-text content")
            if part:
                progress["generated"] = True
                if on_thinking and name in ("reasoning_content", "reasoning_summary") and not thinking:
                    on_thinking(True)
                    thinking = True
                target.append(part)
                if activity := progress.get("activity"):
                    activity.delta(name, part)
                callback = {"reasoning_content": on_reasoning, "reasoning_summary": on_summary}.get(name)
                if callback:
                    callback(part)
                if name in ("content", "refusal") and thinking:
                    on_thinking(False)
                    thinking = False
                if name in ("content", "refusal") and on_text:
                    client.check_cancelled()
                    on_text(part)

    def append_tools(delta):
        nonlocal thinking
        updates = delta.get("tool_calls") or []
        if not isinstance(updates, list):
            raise APIError("API stream contains invalid tool calls")
        if updates and thinking:
            on_thinking(False)
            thinking = False
        for update in updates:
            progress["generated"] = True
            if not isinstance(update, dict) or type(update.get("index")) is not int:
                raise APIError("API stream contains a tool call without an index")
            index = update["index"]
            if not 0 <= index < 128:
                raise APIError("API stream tool call index is out of range")
            call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if update.get("type") not in (None, "function"):
                raise APIError("API returned an unsupported tool call type")
            function = update.get("function") or {}
            if not isinstance(function, dict):
                raise APIError("API stream contains an invalid function")
            _append_fragments(update, function, call)
            if activity := progress.get("activity"):
                activity.delta("tool", function.get("arguments"))
            if on_tool is not None:
                client.check_cancelled()
                on_tool({"index": index, "id": call["id"],
                         "name": call["function"]["name"],
                         "arguments": call["function"]["arguments"]})

    def finish_message():
        client.check_cancelled()
        if thinking:
            on_thinking(False)
        message: dict = {"role": "assistant", "content": "".join(content) or None}
        if phase is not None:
            message["phase"] = phase
        if reasoning:
            message["reasoning_content"] = "".join(reasoning)
        if summary:
            message["reasoning_summary"] = "".join(summary)
        if refusal:
            message["refusal"] = "".join(refusal)
        if calls:
            if sorted(calls) != list(range(len(calls))):
                raise APIError("API stream omitted a tool call index")
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        return _validate_completion({"choices": [{"index": 0, "message": message, "finish_reason": finish,
                                                 "native_finish_reason": native_finish,
                                                 "end_turn": end_turn}], "usage": usage},
                                    phase_fields=phase_fields, transport="chat/sse")

    activity = progress.get("activity")
    try:
        for event in events():
            client.check_cancelled()
            if event == "[DONE]":
                trace["received_done"] = True
                break
            trace["event_count"] += 1
            choices = parse_event(event)
            performance.event()
            for choice in choices:
                delta = parse_choice(choice)
                if any(delta.get(k) for k in ('content', 'reasoning_content', 'reasoning', 'tool_calls', 'refusal')):
                    performance.event(output=True)
                append_text(delta)
                append_tools(delta)
                trace["tool_calls"] = len(calls)
                if choice.get("finish_reason") is not None:
                    finish = choice["finish_reason"]
                    trace["finish_reason"] = _safe_reason(finish)
                if choice.get("native_finish_reason") is not None:
                    if native_finish is not None and native_finish != choice["native_finish_reason"]:
                        raise APIError("API stream changed native finish reason")
                    native_finish = choice["native_finish_reason"]
            if _chat_tail_ready(finish, calls, native_finish, content, refusal):
                _enter_chat_tail(client, activity)
    except STREAM_NETWORK_ERRORS:
        if not _chat_tail_ready(finish, calls, native_finish, content, refusal):
            raise
        client.notice("模型回复已接收完成（未收到服务端结束确认，已保留完整回复）。")
    finally:
        _set_stream_timeout(client, None)
    return finish_message()


def _append_fragments(update, function, call):
    for source, key, target in ((update, "id", call), (function, "name", call["function"]), (function, "arguments", call["function"])):
        value = source.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise APIError("API stream contains invalid tool call fragments")
            target[key] += value
