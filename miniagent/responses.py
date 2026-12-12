"""Project Responses items onto MiniAgent's message and tool history."""

import json

from .messages import PHASES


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
        replay = message.get("responses_items")
        if replay and not message.get("completion_deferred") and not message.get("phase_missing"):
            restored, canonical = project_items(replay)
            # Session tool pairing has been validated against the outer message.
            if (restored.get("tool_calls") == message.get("tool_calls")
                    and restored.get("content") == content and restored.get("phase") == phase):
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
                    and content is None and phase is None and not replay and not message.get("reasoning_content")):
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
