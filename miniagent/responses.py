"""Project Responses items onto MiniAgent's message and tool history."""

import hashlib
import json

from . import performance
from .messages import PHASES
from .inline_markup import resolve_inline_citations, sanitize_for_replay, sanitize_inline_markup
from .native_search import CITATION_TYPES, Trace, include_sources
from .presentation import SEARCH_PROGRESS
from .images import parts
from .capabilities import ENCRYPTED_REASONING, grammar_tools, replayable
from .config import DEEPSEEK_OFFICIAL_BASES
from .tool_protocol import CUSTOM_TOOLS, custom_arguments, project_call, replay_items, response_tool
from .protocol import _phase_fields, _validate_completion
from .transport import (APIError, OutputLimitError, STREAM_NETWORK_ERRORS, STREAM_TAIL_TIMEOUT,
                        _StreamEnded, _events)


PHASE_INSTRUCTION = (
    "Use the native message phase commentary for progress and final_answer for the terminal reply. "
    "Keep phases in separate messages. Omit bracketed markers from the text."
)
# OpenAI and gateways cite with url_citation; Anthropic-style gateways keep
# web_search_result_location. Both carry url and title.
MAX_SEARCH_SOURCES = 20


def prompt_cache_key(session):
    identifier = (getattr(session, "data", None) or {}).get("id")
    if not isinstance(identifier, str) or not identifier:
        return None
    workspace = str(getattr(session, "workspace", "") or "")
    digest = hashlib.sha256(f"{workspace}\0{identifier}".encode("utf-8")).hexdigest()[:24]
    return f"miniagent-{digest}"


def sync_cache_key(client, session):
    if hasattr(client, "prompt_cache_key"):
        client.prompt_cache_key = prompt_cache_key(session)


def for_replay(message, config):
    if replayable(message, config):
        return message
    clean = dict(message)
    clean.pop("reasoning_content", None)
    if clean.get("responses_items"):
        clean["responses_items"] = [i for i in clean["responses_items"]
                                    if not isinstance(i, dict) or i.get("type") != "reasoning"]
    return clean


def _tool_output_item(message, content, runtime_polls):
    call_id = message["tool_call_id"]
    if call_id in runtime_polls:
        arguments = runtime_polls[call_id]
        return {"type": "message", "role": "user",
                "content": f"MiniAgent runtime: Automatic poll_command observation for {arguments}:\n" + content}
    if url := message.get("tool_audio_url"):
        return {"type": "function_call_output", "call_id": call_id,
                "output": parts(content, [url], responses=True)}
    if url := message.get("tool_image_url"):
        image_item = {"type": "input_image", "image_url": url}
        if detail := message.get("tool_image_detail"):
            image_item["detail"] = detail
        return {"type": "function_call_output", "call_id": call_id,
                "output": [{"type": "input_text", "text": content}, image_item]}
    return {"type": "function_call_output", "call_id": call_id, "output": content}


def payload(config, messages, tools, stream, *, allow_grammar=True, prompt_cache_key=None):
    items = []
    runtime_polls = {}
    for message in messages:
        role = message["role"]
        content = message.get("content")
        if urls := message.get("input_images"):
            content = parts(content, urls, responses=True, detail=config.image_detail)
        if role == "tool":
            items.append(_tool_output_item(message, content, runtime_polls))
            continue
        if role != "assistant":
            items.append({"type": "message", "role": role, "content": content})
            continue
        phase = message.get("phase")
        if message.get("completion_deferred"):
            phase = "commentary"
            content = "Unaccepted draft; required checks were still pending:\n" + (content or "")
        elif message.get("phase_missing"):
            content = "Previous reply with unconfirmed phase:\n" + (content or "")
        message = for_replay(message, config)
        if canonical := _replay(message, content, phase):
            items.extend(canonical)
            continue
        if reasoning := message.get("reasoning_content"):
            items.append({"type": "reasoning", "content": [{"type": "reasoning_text", "text": reasoning}]})
        if lead := message.get("search_lead"):
            items.append({"type": "message", "role": "assistant", "content": lead, "phase": "commentary"})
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
    return request_body(config, items, tools, stream, allow_grammar, prompt_cache_key=prompt_cache_key)


def request_body(config, items, tools, stream, allow_grammar=True, *, prompt_cache_key=None):
    grammar = grammar_tools(config) if allow_grammar else ()
    items = [_sanitize_outbound_item(item) for item in replay_items(items, grammar)]
    result = {"model": config.model, "input": items, "stream": stream,
              "max_output_tokens": config.max_tokens, "instructions": PHASE_INSTRUCTION}
    result["reasoning"] = {"summary": "auto"}
    if config.reasoning_effort != "auto":
        result["reasoning"]["effort"] = config.reasoning_effort
    if config.api_base not in DEEPSEEK_OFFICIAL_BASES:
        result["include"] = [ENCRYPTED_REASONING]
        if prompt_cache_key:
            result["prompt_cache_key"] = prompt_cache_key
    if tools:
        result["tools"] = [response_tool(config, tool["function"], grammar) for tool in tools]
        include_sources(result, config.api_base)
    return result


def _sanitize_outbound_item(item):
    if not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "assistant":
        return item
    content = item.get("content")
    if isinstance(content, str):
        cleaned = sanitize_for_replay(content)
        return item if cleaned == content else {**item, "content": cleaned}
    if isinstance(content, list):
        updated = [{**part, "text": sanitize_for_replay(part["text"])}
                   if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str)
                   else part for part in content]
        return item if updated == content else {**item, "content": updated}
    return item


def _part_text(part):
    text = part["text"]
    if part.get("type") == "output_text":
        return resolve_inline_citations(text, part.get("annotations"))
    return text


def _validated_parts(parts, expected, error):
    if not isinstance(parts, list) or any(
            not isinstance(part, dict) or part.get("type") != expected or not isinstance(part.get("text"), str)
            for part in parts):
        raise ValueError(error)
    return parts


def _optional_str(item, key, error):
    value = item.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(error)
    return value or None


def _project_reasoning(item, message):
    summary = item.get("summary")
    if summary is not None:
        _validated_parts(summary, "summary_text", "Invalid public reasoning summary")
    if summary:
        message["reasoning_summary"] = "\n".join(filter(None, [
            message.get("reasoning_summary"), *(part["text"] for part in summary)]))
    item_id = _optional_str(item, "id", "Invalid reasoning item id")
    encrypted = _optional_str(item, "encrypted_content", "Invalid encrypted reasoning content")
    parts = item.get("content")
    if parts is not None:
        _validated_parts(parts, "reasoning_text", "Responses API returned an invalid content part")
    text = "".join(part["text"] for part in parts) if parts else ""
    if not encrypted and not parts:
        return None, ""
    replay = {"type": "reasoning"}
    if encrypted:
        if item_id:
            replay["id"] = item_id
        replay["encrypted_content"] = encrypted
        replay["summary"] = [{"type": "summary_text", "text": part["text"]} for part in (summary or ())]
    if parts:
        replay["content"] = [{"type": "reasoning_text", "text": part["text"]} for part in parts]
    return replay, text


def project_items(output, *, allow_legacy_custom=False):
    """Validate completed items and keep only fields supported in replay."""
    if not isinstance(output, list):
        raise ValueError("Responses API returned an invalid output array")
    message = {"role": "assistant", "content": None}
    items, text, reasoning, calls = [], [], [], []
    searched_at = 0
    for item in output:
        if not isinstance(item, dict):
            raise ValueError("Responses API returned an unfinished or invalid output item")
        kind = item.get("type")
        # Server-side search steps are display metadata; a failed step (DeepSeek
        # deep search) does not invalidate the response.
        if kind == "web_search_call":
            searched_at = len(text)
            continue
        if item.get("status") not in (None, "completed"):
            raise ValueError("Responses API returned an unfinished or invalid output item")
        if kind in ("function_call", "custom_tool_call"):
            call, wire = project_call(item, allow_legacy_custom=allow_legacy_custom)
            calls.append(call)
            items.append(wire)
            continue
        if kind not in ("message", "reasoning"):
            raise ValueError("Responses API returned an unsupported output item")
        if kind == "reasoning":
            replay, value = _project_reasoning(item, message)
            if value:
                reasoning.append(value)
            if replay is not None:
                items.append(replay)
            continue
        parts = _validated_parts(item.get("content"), "output_text",
                                 "Responses API returned an invalid content part")
        value = "".join(_part_text(part) for part in parts)
        phase = item.get("phase")
        if item.get("role") != "assistant" or phase not in (*PHASES, None):
            raise ValueError("Responses API returned an invalid assistant role or phase")
        if message.get("phase") == "final_answer":
            raise ValueError("Responses API returned another message after the final answer")
        if phase is not None:
            message["phase"] = phase
        else:
            message.pop("phase", None)
        text.append(value)
        replay = {"type": kind, "role": "assistant",
                  "content": [{"type": "output_text", "text": value}]}
        if phase is not None:
            replay["phase"] = phase
        items.append(replay)
    text = _split_search_lead(message, text, searched_at)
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


def _split_search_lead(message, text, searched_at):
    """Keep text written before a server-side search apart as its lead-in.

    The search card then sits between it and the answer, even when a gateway
    omits message phases.
    """
    if 0 < searched_at < len(text) and any(text[:searched_at]):
        message["search_lead"] = "\n\n".join(part for part in text[:searched_at] if part)
        return text[searched_at:]
    return text


def search_notes(output):
    """Server-side actions are display metadata, never executable function calls."""
    found = extract_web_search(output)
    notes = []
    if found["searched"]:
        detail = "、".join(found["queries"])[:512]
        notes.append("模型调用了厂商自带搜索" + (f" · {detail}" if detail else ""))
    for source in found["sources"][:MAX_SEARCH_SOURCES]:
        title = source["title"].replace("\n", " ")[:160]
        notes.append("来源 · " + (title + " " if title else "") + source["url"])
    return notes


def citations(annotations):
    for ref in annotations if isinstance(annotations, list) else ():
        if not isinstance(ref, dict) or ref.get("type") not in CITATION_TYPES:
            continue
        url = ref.get("url")
        if _valid_url(url):
            title = ref.get("title")
            yield "来源 · " + (title[:160] + " " if isinstance(title, str) else "") + url


def extract_web_search(output):
    """Extract queries, sources and summary text from OpenAI, Gemini, Claude and DeepSeek outputs.

    Cited sources come first so that a display cap keeps what the answer used.
    """
    queries, sources, by_url, texts = [], [], {}, []
    searched = False
    items = [item for item in (output if isinstance(output, (list, tuple)) else list(output or ()))
             if isinstance(item, dict)]
    for item in items:
        if item.get("type") == "message":
            _collect_message_sources(item.get("content"), sources, by_url, texts)
    for item in items:
        if item.get("type") == "web_search_call":
            searched = True
            _collect_search_call(item, queries, sources, by_url)
    return {"searched": searched, "queries": list(dict.fromkeys(queries)),
            "sources": sources, "summary": "\n\n".join(t for t in texts if t).strip()}


def _valid_url(url):
    return (isinstance(url, str) and url.startswith(("https://", "http://")) and url.isprintable()
            and not any(c.isspace() for c in url))


def _add_source(url, title, sources, by_url):
    if not _valid_url(url):
        return
    clean_title = title.strip()[:200] if isinstance(title, str) else ""
    if url in by_url:
        if clean_title and not by_url[url]["title"]:
            by_url[url]["title"] = clean_title
        return
    entry = {"url": url, "title": clean_title}
    by_url[url] = entry
    sources.append(entry)


def _list(value):
    return value if isinstance(value, list) else []


def _collect_search_call(item, queries, sources, by_url):
    """OpenAI/Gemini/DeepSeek use action.sources, DeepSeek pages use page, Claude gateways use results."""
    action = item.get("action")
    if isinstance(action, dict):
        for q in [action.get("query"), *_list(action.get("queries"))]:
            if isinstance(q, str) and q.strip():
                queries.append(q.strip())
        found = _list(action.get("sources"))
    else:
        found = []
    page = item.get("page")
    for src in [*found, *([page] if isinstance(page, dict) else []), *_list(item.get("results"))]:
        if isinstance(src, dict):
            _add_source(src.get("url"), src.get("title"), sources, by_url)


def _collect_message_sources(content, sources, by_url, texts):
    for part in content if isinstance(content, list) else ():
        if not isinstance(part, dict):
            continue
        if part.get("type") == "output_text" and isinstance(part.get("text"), str):
            resolved = resolve_inline_citations(part["text"], part.get("annotations"))
            texts.append(sanitize_inline_markup(resolved).strip())
        for ref in part.get("annotations") or ():
            if isinstance(ref, dict) and ref.get("type") in CITATION_TYPES:
                _add_source(ref.get("url"), ref.get("title"), sources, by_url)


def completion(result, phase_fields=None, transport=None, trace=None):
    if not isinstance(result, dict):
        raise APIError("Responses API returned an invalid response")
    if result.get("status") != "completed":
        details = result.get("incomplete_details")
        if isinstance(details, dict) and details.get("reason") == "max_output_tokens":
            raise OutputLimitError()
        raise APIError("Responses API did not finish successfully; no tool calls were accepted")
    try:
        message, items = project_items(result.get("output"))
    except ValueError as exc:
        raise APIError(str(exc)) from None
    message["responses_items"] = items
    (trace or Trace()).finish(result["output"], message)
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

def update_part(kind, chunk, parts, callback):
    key = (chunk.get("output_index", 0), chunk.get("summary_index", chunk.get("content_index", 0)))
    if any(type(i) is not int or i < 0 for i in key):
        raise APIError("Invalid reasoning index")
    delta = kind.endswith(".delta")
    part = chunk.get("delta" if delta else "text")
    if not isinstance(part, str):
        raise APIError("Invalid reasoning text")
    first = key not in parts
    previous = parts.get(key, "")
    current = previous + part if delta else part
    parts[key] = current
    if callback and current.startswith(previous) and current != previous:
        callback(("\n" if first and len(parts) > 1 else "") + current[len(previous):])


def _completed_message_ready(item) -> bool:
    if not isinstance(item, dict) or item.get("type") != "message":
        return False
    if item.get("status") not in (None, "completed") or item.get("phase") == "commentary":
        return False
    items = item.get("content")
    if not isinstance(items, list):
        return False
    return any(isinstance(part, dict) and (
        (part.get("type") == "output_text" and isinstance(part.get("text"), str) and part["text"].strip())
        or (part.get("type") == "refusal" and isinstance(part.get("refusal"), str) and part["refusal"].strip())
    ) for part in items)


class _ResponseTail:
    """Track completed items so pure-text replies survive tail stalls without accepting tools."""

    def __init__(self):
        self.open_items: set[int] = set()
        self.completed: dict[int, dict] = {}
        self.extra: list[dict] = []
        self.has_tool = False

    def observe(self, kind: str, chunk: dict) -> None:
        item = chunk.get("item")
        if not isinstance(item, dict):
            return
        index = chunk.get("output_index")
        if item.get("type") in ("function_call", "custom_tool_call"):
            self.has_tool = True
        if kind == "response.output_item.added" and type(index) is int:
            self.open_items.add(index)
        elif kind == "response.output_item.done":
            if type(index) is int:
                self.open_items.discard(index)
                self.completed[index] = item
            else:
                self.extra.append(item)

    def items(self) -> list[dict]:
        return [self.completed[index] for index in sorted(self.completed)] + list(self.extra)

    def ready(self, previews: dict) -> bool:
        if self.open_items or self.has_tool or previews:
            return False
        return any(_completed_message_ready(item) for item in self.items())


def _set_tail_timeout(client, seconds):
    if hasattr(client, "set_stream_timeout"):
        client.set_stream_timeout(seconds)


def _sync_tail_timeout(client, activity, ready, kind):
    if ready:
        _set_tail_timeout(client, STREAM_TAIL_TIMEOUT)
        if activity and hasattr(activity, "waiting_tail"):
            activity.waiting_tail()
    elif kind == "response.output_item.added":
        _set_tail_timeout(client, None)


def _first_output(kind, chunk):
    if kind.endswith('.delta'):
        return bool(chunk.get('delta'))
    item = chunk.get('item')
    return (kind == 'response.output_item.added' and isinstance(item, dict)
            and item.get('type') in ('function_call', 'custom_tool_call', 'web_search_call'))


def stream(client, response, callbacks, progress, phase_fields):
    on_text, on_tool = callbacks.text, callbacks.tool
    on_summary, on_thinking, on_reasoning = callbacks.summary, callbacks.thinking, callbacks.reasoning
    thinking = False
    previews = {}
    custom_inputs = {}
    summary_parts = {}
    reasoning_parts = {}
    searches = Trace()
    tail = _ResponseTail()
    text_key = None
    preview_enabled = on_text is not None
    terminal = ("response.completed", "response.incomplete", "response.failed",
                "response.cancelled", "response.canceled", "error")

    def parse_event(event):
        client.check_cancelled()
        try:
            chunk = json.loads(event)
        except ValueError:
            raise APIError("Responses API stream contains invalid JSON") from None
        if not isinstance(chunk, dict):
            raise APIError("Responses API stream contains an invalid event")
        kind = chunk.get("type")
        if kind == 'error' or chunk.get('error'):
            raise client.provider_failure(chunk)
        if kind == 'response.failed' and isinstance(failed := chunk.get('response'), dict) and failed.get('error'):
            raise client.provider_failure(failed)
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
                "response.function_call_arguments.", "response.custom_tool_call_input.")) or item_type in (
                    "message", "function_call", "custom_tool_call")):
            on_thinking(False)
            thinking = False

    def finish(kind, chunk):
        result = chunk.get("response")
        if kind != "response.completed" and (not isinstance(result, dict) or result.get("status") == "completed"):
            raise APIError("Responses API did not finish successfully; no tool calls were accepted")
        result = completion(result, phase_fields, "responses/sse", searches)
        message = result["choices"][0]["message"]
        finish_parts(message)
        if on_tool:
            calls = result["choices"][0]["message"].get("tool_calls", [])
            for index, call in enumerate(calls):
                client.check_cancelled()
                if not any(p["id"] == call["id"] for p in previews.values()):
                    on_tool({"index": len(previews) + index, "id": call["id"], **call["function"]})
        return result

    def finish_parts(message):
        if summary_parts and not message.get("reasoning_summary"):
            message["reasoning_summary"] = "\n".join(summary_parts[k] for k in sorted(summary_parts))
        if reasoning_parts and not message.get("reasoning_content"):
            message["reasoning_content"] = "".join(reasoning_parts[k] for k in sorted(reasoning_parts))

    def update_item(kind, chunk):
        item = chunk.get("item")
        if not isinstance(item, dict):
            return
        if item.get("type") == "web_search_call":
            if not any(r.get("seen") for r in searches.rows) and not searches.unlinked:
                client.notice(SEARCH_PROGRESS + "…")
            searches.observe(item, chunk.get("output_index"))
        if kind == "response.output_item.done" and item.get("type") == "reasoning":
            for field, target, expected in (("summary", summary_parts, "summary_text"),
                                            ("content", reasoning_parts, "reasoning_text")):
                parts = item.get(field) or []
                if not isinstance(parts, list):
                    raise APIError("Invalid reasoning parts")
                for i, part in enumerate(parts):
                    if isinstance(part, dict) and part.get("type") == expected:
                        update_part("done", dict(output_index=chunk.get("output_index", 0),
                                    content_index=i, text=part.get("text")), target, None)

    def start_preview(item, index):
        if item.get("type") == "custom_tool_call":
            raw = item.get("input", "")
            name = item.get("name")
            if not isinstance(raw, str) or not isinstance(name, str) or name not in CUSTOM_TOOLS:
                raise APIError("Invalid custom tool preview")
            custom_inputs[index] = raw
            item = {**item, "type": "function_call", "arguments": custom_arguments(name, raw, preview=True)}
        if item.get("type") == "function_call":
            preview = {"index": len(previews), "id": item.get("call_id", ""),
                       "name": item.get("name", ""), "arguments": item.get("arguments", "")}
            if not all(isinstance(preview[k], str) for k in ("id", "name", "arguments")):
                raise APIError("Invalid streaming function metadata")
            previews[index] = preview
            if on_tool:
                on_tool(preview.copy())

    def update_tools(kind, chunk):
        index = chunk.get("output_index")
        if kind == "response.output_item.added" and type(index) is int and isinstance(chunk.get("item"), dict):
            start_preview(chunk["item"], index)
        if kind.startswith("response.custom_tool_call_input.") and type(index) is int:
            update_custom(kind, chunk, index)
        if kind == "response.function_call_arguments.delta" and type(index) is int:
            preview = previews.get(index)
            if preview and isinstance(chunk.get("delta"), str):
                preview["arguments"] += chunk["delta"]
                if on_tool:
                    on_tool(preview.copy())

    def update_custom(kind, chunk, index):
        if index not in custom_inputs or not on_tool:
            return
        if kind.endswith(".delta") and isinstance(chunk.get("delta"), str):
            custom_inputs[index] += chunk["delta"]
        elif kind.endswith(".done") and isinstance(chunk.get("input"), str):
            custom_inputs[index] = chunk["input"]
        else:
            return
        previews[index]["arguments"] = custom_arguments(previews[index]["name"], custom_inputs[index], preview=True)
        on_tool(previews[index].copy())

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

    def handle_non_terminal(kind, chunk):
        if kind.startswith(("response.output_item.", "response.web_search_call.")) or kind.endswith((".delta", ".done")):
            progress["generated"] = True
        if kind in ("response.reasoning_text.delta", "response.reasoning_text.done"):
            update_part(kind, chunk, reasoning_parts, on_reasoning)
        if kind in ("response.reasoning_summary_text.delta", "response.reasoning_summary_text.done"):
            update_part(kind, chunk, summary_parts, on_summary)
        if kind.startswith("response.output_item."):
            update_item(kind, chunk)
            tail.observe(kind, chunk)
        update_tools(kind, chunk)
        if kind in ("response.output_text.delta", "response.output_text.done"):
            update_text(kind, chunk)
        _sync_tail_timeout(client, activity, tail.ready(previews), kind)

    activity = progress.get("activity")
    try:
        for event in _events(response, "a Responses terminal event", terminal_events=terminal, activity=activity):
            kind, chunk = parse_event(event)
            performance.event(output=_first_output(kind, chunk))
            searches.event(kind, chunk)
            if activity and kind.endswith(".delta"):
                activity.delta(kind, chunk.get("delta"))
            update_thinking(kind, chunk)
            if kind in terminal:
                return finish(kind, chunk)
            handle_non_terminal(kind, chunk)
    except (*STREAM_NETWORK_ERRORS, _StreamEnded):
        if not tail.ready(previews):
            raise
        if thinking and on_thinking:
            on_thinking(False)
            thinking = False
        result = finish("response.completed", {"response": {"status": "completed", "output": tail.items()}})
        client.notice("模型回复已接收完成（未收到服务端结束确认，已保留完整回复）。")
        return result
    finally:
        _set_tail_timeout(client, None)
    raise AssertionError("SSE parser returned without a Responses terminal event")


def _has_encrypted_reasoning(items):
    return any(isinstance(item, dict) and item.get("type") == "reasoning" and item.get("encrypted_content")
               for item in items)


def _replay(message, content, phase):
    replay = message.get("responses_items")
    if replay and not message.get("completion_deferred") and not message.get("phase_missing"):
        try:
            restored, canonical = project_items(replay, allow_legacy_custom=True)
        except ValueError:
            return None
        # Only replay items that match the session's validated outer message.
        reasoning_matches = (
            restored.get("reasoning_content") == message.get("reasoning_content")
            or (restored.get("reasoning_content") is None and _has_encrypted_reasoning(canonical))
        )
        if (restored.get("tool_calls") == message.get("tool_calls")
                and reasoning_matches
                and restored.get("content") == content and restored.get("phase") == phase):
            return canonical
    return None
