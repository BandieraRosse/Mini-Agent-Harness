"""Project Responses items onto MiniAgent's message and tool history."""

import json

from .messages import PHASES
from .images import parts
from .protocol import _phase_fields, _validate_completion
from .transport import APIError, _events


PHASE_INSTRUCTION = (
    "Use the native message phase commentary for progress and final_answer for the terminal reply. "
    "Keep phases in separate messages. Omit bracketed markers from the text."
)


def payload(config, messages, tools, stream):
    items = []
    runtime_polls = {}
    for message in messages:
        role = message["role"]
        content = message.get("content")
        if urls := message.get("input_images"):
            content = parts(content, urls, responses=True)
        if role == "tool":
            call_id = message["tool_call_id"]
            if call_id in runtime_polls:
                arguments = runtime_polls[call_id]
                items.append({"type": "message", "role": "user",
                              "content": f"MiniAgent runtime: Automatic poll_command observation for {arguments}:\n"
                                         + content})
            else:
                items.append({"type": "function_call_output", "call_id": call_id, "output": content})
            continue
        if role != "assistant":
            items.append({"type": "message", "role": role, "content": content})
            continue
        phase = message.get("phase")
        if message.get("completion_deferred"):
            phase = "commentary"
            content = "Unaccepted draft; required job results were still pending:\n" + (content or "")
        elif message.get("phase_missing"):
            content = "Previous reply with unconfirmed phase:\n" + (content or "")
        if canonical := _replay(message, content, phase):
            items.extend(canonical)
            continue
        if reasoning := message.get("reasoning_content"):
            items.append({"type": "reasoning", "content": [{"type": "reasoning_text", "text": reasoning}]})
        if content or message.get("refusal"):
            item = {"type": "message", "role": "assistant", "content": content or message["refusal"]}
            if phase:
                item["phase"] = phase
            items.append(item)
        for call in message.get("tool_calls", ()):
            call_id, function = call["id"], call["function"]
            # Older sessions persist automatic polls as assistant/tool pairs.
            if (call_id.startswith("runtime_") and function["name"] == "poll_command"
                    and content is None and phase is None and not message.get("responses_items") and not message.get("reasoning_content")):
                runtime_polls[call_id] = function["arguments"]
            else:
                items.append({"type": "function_call", "call_id": call_id, **function})
    result = {"model": config.model, "input": items, "stream": stream,
              "max_output_tokens": config.max_tokens, "instructions": PHASE_INSTRUCTION}
    if config.provider == "openai" and config.model == "gpt-6-luna":
        result["reasoning"] = {"effort": "high", "summary": "auto"}
    if tools:
        result["tools"] = [{"type": "function", **tool["function"]} for tool in tools]
    return result


def project_items(output):
    """Validate completed items and keep only fields supported in replay."""
    if not isinstance(output, list):
        raise ValueError("Responses API returned an invalid output array")
    message = {"role": "assistant", "content": None}
    items, text, reasoning, calls = [], [], [], []
    for item in output:
        if not isinstance(item, dict) or item.get("status") not in (None, "completed"):
            raise ValueError("Responses API returned an unfinished or invalid output item")
        kind = item.get("type")
        if kind == "function_call":
            call_id, name, arguments = item.get("call_id"), item.get("name"), item.get("arguments")
            if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
                raise ValueError("Responses API returned incomplete function metadata")
            if isinstance(arguments, dict):
                arguments = json.dumps(arguments, ensure_ascii=False)
            if not isinstance(arguments, str):
                raise ValueError("Responses API returned invalid function arguments")
            function = {"name": name, "arguments": arguments}
            calls.append({"id": call_id, "type": "function", "function": function})
            items.append({"type": kind, "call_id": call_id, **function})
            continue
        if kind not in ("message", "reasoning"):
            raise ValueError("Responses API returned an unsupported output item")
        if kind == "reasoning":
            summary = item.get("summary", [])
            if not isinstance(summary, list) or any(not isinstance(part, dict)
                    or part.get("type") != "summary_text" or not isinstance(part.get("text"), str)
                    for part in summary):
                raise ValueError("Invalid public reasoning summary")
            if summary:
                message["reasoning_summary"] = "\n".join(filter(None, [
                    message.get("reasoning_summary"), *(part["text"] for part in summary)]))
            if item.get("content") is None:
                continue
        parts = item.get("content")
        part_type = "output_text" if kind == "message" else "reasoning_text"
        if not isinstance(parts, list) or any(
                not isinstance(part, dict) or part.get("type") != part_type or not isinstance(part.get("text"), str)
                for part in parts):
            raise ValueError("Responses API returned an invalid content part")
        value = "".join(part["text"] for part in parts)
        if kind == "reasoning":
            reasoning.append(value)
            items.append({"type": kind, "content": [{"type": part_type, "text": part["text"]} for part in parts]})
            continue
        phase = item.get("phase")
        if item.get("role") != "assistant" or (phase is not None and phase not in PHASES):
            raise ValueError("Responses API returned an invalid assistant role or phase")
        if message.get("phase") == "final_answer":
            raise ValueError("Responses API returned another message after the final answer")
        if phase is not None:
            message["phase"] = phase
        else:
            message.pop("phase", None)
        text.append(value)
        replay = {"type": kind, "role": "assistant",
                  "content": [{"type": part_type, "text": value}]}
        if phase is not None:
            replay["phase"] = phase
        items.append(replay)
    message["content"] = "\n\n".join(part for part in text if part) or None
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = calls
        if message.get("phase") != "final_answer":
            message["phase"] = "commentary"
    if message.get("phase") == "final_answer" and not text[-1].strip():
        raise ValueError("Responses API returned an empty final answer")
    return message, items


def completion(result, phase_fields=None, transport=None):
    if not isinstance(result, dict):
        raise APIError("Responses API returned an invalid response")
    if result.get("status") != "completed":
        details = result.get("incomplete_details")
        if isinstance(details, dict) and details.get("reason") == "max_output_tokens":
            raise APIError("Model output reached its token limit; no tool calls were accepted")
        raise APIError("Responses API did not finish successfully; no tool calls were accepted")
    try:
        message, items = project_items(result.get("output"))
    except ValueError as exc:
        raise APIError(str(exc)) from None
    message["responses_items"] = items
    if phase_fields is not None:
        _phase_fields(phase_fields, "response", result)
        for item in result["output"]:
            _phase_fields(phase_fields, "output[*]", item)
    reason = "tool_calls" if message.get("tool_calls") else "stop"
    usage = result.get("usage")
    return _validate_completion({"choices": [{"index": 0, "message": message, "finish_reason": reason,
                                              "end_turn": result.get("end_turn")}],
                                 "usage": usage if isinstance(usage, dict) else {}},
                                phase_fields=phase_fields, transport=transport)

def stream(client, response, callbacks, progress, phase_fields):
    on_text, on_tool = callbacks.text, callbacks.tool
    on_summary, on_thinking, on_reasoning = callbacks.summary, callbacks.thinking, callbacks.reasoning
    thinking = False
    previews = {}
    summary_parts = {}
    text_key = None
    preview_enabled = on_text is not None
    terminal = ("response.completed", "response.incomplete", "response.failed", "error")

    def parse_event(event):
        client.check_cancelled()
        try:
            chunk = json.loads(event)
        except ValueError:
            raise APIError("Responses API stream contains invalid JSON") from None
        if not isinstance(chunk, dict):
            raise APIError("Responses API stream contains an invalid event")
        kind = chunk.get("type")
        if kind == "error" or chunk.get("error"):
            raise APIError(client._error_body(event.encode("utf-8")))
        if not isinstance(kind, str):
            raise APIError("Responses API stream contains an invalid event")
        if phase_fields is not None:
            _phase_fields(phase_fields, "event", chunk)
            _phase_fields(phase_fields, "event.item", chunk.get("item"))
        return kind, chunk

    def update_thinking(kind, chunk):
        nonlocal thinking
        item = chunk.get("item")
        item_type = item.get("type") if isinstance(item, dict) else None
        if (kind.startswith(("response.reasoning_text.", "response.reasoning_summary_"))
                or (kind == "response.output_item.added" and item_type == "reasoning")):
            progress["generated"] = True
            if not thinking and on_thinking:
                on_thinking(True)
                thinking = True
        elif thinking and (kind in terminal or kind.startswith(("response.output_text.",
                "response.function_call_arguments.")) or item_type in ("message", "function_call")):
            on_thinking(False)
            thinking = False

    def finish(kind, chunk):
        result = chunk.get("response")
        if kind != "response.completed" and (not isinstance(result, dict) or result.get("status") == "completed"):
            raise APIError("Responses API did not finish successfully; no tool calls were accepted")
        result = completion(result, phase_fields, "responses/sse")
        message = result["choices"][0]["message"]
        if summary_parts and not message.get("reasoning_summary"):
            message["reasoning_summary"] = "\n".join(summary_parts[k] for k in sorted(summary_parts))
        if on_tool:
            calls = result["choices"][0]["message"].get("tool_calls", [])
            for index, call in enumerate(calls):
                client.check_cancelled()
                if not any(p["id"] == call["id"] for p in previews.values()):
                    on_tool({"index": len(previews) + index, "id": call["id"], **call["function"]})
        return result

    def update_summary(kind, chunk):
        key = (chunk.get("output_index", 0), chunk.get("summary_index", 0))
        if any(type(i) is not int or i < 0 for i in key):
            raise APIError("Invalid reasoning summary index")
        part = chunk.get("delta" if kind.endswith(".delta") else "text")
        if not isinstance(part, str):
            raise APIError("Invalid public reasoning summary")
        first = key not in summary_parts
        previous = summary_parts.get(key, "")
        current = previous + part if kind.endswith(".delta") else part
        summary_parts[key] = current
        if on_summary and current.startswith(previous) and current != previous:
            on_summary(("\n" if first and len(summary_parts) > 1 else "") + current[len(previous):])

    def update_tools(kind, chunk):
        index = chunk.get("output_index")
        if kind == "response.output_item.added" and type(index) is int and isinstance(chunk.get("item"), dict):
            item = chunk["item"]
            if item.get("type") == "function_call":
                preview = {"index": len(previews), "id": item.get("call_id", ""),
                           "name": item.get("name", ""), "arguments": item.get("arguments", "")}
                if not all(isinstance(preview[k], str) for k in ("id", "name", "arguments")):
                    raise APIError("Invalid streaming function metadata")
                previews[index] = preview
                if on_tool:
                    on_tool(preview.copy())
        if kind == "response.function_call_arguments.delta" and type(index) is int:
            preview = previews.get(index)
            if preview and isinstance(chunk.get("delta"), str):
                preview["arguments"] += chunk["delta"]
                if on_tool:
                    on_tool(preview.copy())

    def update_text(kind, chunk):
        nonlocal text_key, preview_enabled
        key = (chunk.get("output_index", 0), chunk.get("content_index", 0))
        done = kind.endswith(".done")
        part = chunk.get("text" if done else "delta")
        if not isinstance(part, str) or any(type(i) is not int or i < 0 for i in key):
            raise APIError("Responses API stream contains invalid text or index")
        progress["generated"] = True
        # Append only ordered parts. On interleaving, wait for the authoritative
        # completed output instead of appending an earlier item out of order.
        if text_key is not None and key < text_key:
            preview_enabled = False
        if not preview_enabled or not part:
            return
        if done and key == text_key:
            return
        separator = "\n\n" if text_key and text_key[0] != key[0] else ""
        text_key = key
        on_text(separator + part)

    for event in _events(response, "a Responses terminal event", terminal_events=terminal):
        kind, chunk = parse_event(event)
        update_thinking(kind, chunk)
        if kind in terminal:
            return finish(kind, chunk)
        if kind.startswith("response.output_item.") or kind.endswith((".delta", ".done")):
            progress["generated"] = True
        if kind == "response.reasoning_text.delta" and on_reasoning:
            part = chunk.get("delta")
            if not isinstance(part, str):
                raise APIError("Invalid DeepSeek reasoning delta")
            if part:
                on_reasoning(part)
        if kind in ("response.reasoning_summary_text.delta", "response.reasoning_summary_text.done"):
            update_summary(kind, chunk)
        update_tools(kind, chunk)
        if kind in ("response.output_text.delta", "response.output_text.done"):
            update_text(kind, chunk)
    raise AssertionError("SSE parser returned without a Responses terminal event")


def _replay(message, content, phase):
    replay = message.get("responses_items")
    if replay and not message.get("completion_deferred") and not message.get("phase_missing"):
        restored, canonical = project_items(replay)
        # Only replay items that match the session's validated outer message.
        if (restored.get("tool_calls") == message.get("tool_calls")
                and restored.get("content") == content and restored.get("phase") == phase):
            return canonical
    return None
