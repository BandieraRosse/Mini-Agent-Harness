"""Chat Completions request mapping and incremental assembly."""
import json

from .images import parts
from .protocol import _phase_fields, _validate_completion
from .transport import APIError, _events, _StreamEnded


CHAT_PHASE_INSTRUCTION = (
    "Start each assistant text message with exactly one marker: [commentary] for progress "
    "or [final_answer] for the terminal reply. Tool calls alone need no text."
)


def payload(config, messages, tools, stream):
    clean_messages = []
    for message in messages:
        clean = dict(message)
        if urls := clean.pop("input_images", None):
            clean["content"] = parts(clean["content"], urls, responses=False)
        clean.pop("summary_seconds", None)
        clean.pop("reply_seconds", None)
        clean.pop("deepseek_thinking", None)
        clean.pop("reasoning_summary", None)
        clean.pop("responses_reasoning", None)
        clean.pop("responses_items", None)
        clean.pop("phase_confirmation", None)
        phase = clean.pop("phase", None)
        if clean.pop('phase_missing', False):
            clean['content'] = 'Previous reply with unconfirmed phase:\n' + (clean.get('content') or '')
        if clean.pop('completion_deferred', False):
            phase = 'commentary'
            clean['content'] = 'Unaccepted draft; required job results were still pending:\n' + (clean.get('content') or '')
        if phase and isinstance(clean.get("content"), str):
            clean["content"] = f"[{phase}]\n" + clean["content"]
        if config.provider == "openai":
            clean.pop("reasoning_content", None)
        clean_messages.append(clean)
    if clean_messages and clean_messages[0]["role"] == "system":
        clean_messages[0]["content"] += "\n\n" + CHAT_PHASE_INSTRUCTION
    payload: dict = {"model": config.model, "messages": clean_messages, "stream": stream}
    limit_field = "max_completion_tokens" if config.provider == "openai" else "max_tokens"
    payload[limit_field] = config.max_tokens
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return payload

def stream(client, response, callbacks, progress, phase_fields):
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
            yield from _events(response)
        except _StreamEnded as error:
            # Report enough to distinguish pre-output EOF from a lost final
            # marker without logging response text or tool arguments.
            raise APIError(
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
        if chunk.get("error"):
            raise APIError(client._error_body(event.encode("utf-8")))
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
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise APIError("API stream contains an unexpected choice index")
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise APIError("API stream contains an invalid delta")
        if finish is not None:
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

    for event in events():
        client.check_cancelled()
        if event == "[DONE]":
            break
        for choice in parse_event(event):
            delta = parse_choice(choice)
            append_text(delta)
            append_tools(delta)
            if choice.get("finish_reason") is not None:
                finish = choice["finish_reason"]
            if choice.get("native_finish_reason") is not None:
                if native_finish is not None and native_finish != choice["native_finish_reason"]:
                    raise APIError("API stream changed native finish reason")
                native_finish = choice["native_finish_reason"]
    return finish_message()


def _append_fragments(update, function, call):
    for source, key, target in ((update, "id", call), (function, "name", call["function"]), (function, "arguments", call["function"])):
        value = source.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise APIError("API stream contains invalid tool call fragments")
            target[key] += value
