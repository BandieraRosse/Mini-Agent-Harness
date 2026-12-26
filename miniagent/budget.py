"""Provider-independent context budgeting; estimates are not exact tokenization."""

import hashlib
import json
import re

_HAN = re.compile(r"[\u4e00-\u9fff]+")
_ANSI_ESCAPE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_EXCESS_BLANKS = re.compile(r"(?:\r?\n){3,}")

CONTEXT_TOKENS = 256_000
READ_DEDUP_MIN_CHARS = 200
EDIT_TOOLS = {"write_file", "edit_file"}
LEGACY_EDIT_TOOLS = {"create_file", "replace_text", "apply_patch", "repair_patch"}
ALL_EDIT_TOOLS = EDIT_TOOLS | LEGACY_EDIT_TOOLS
COMMAND_TOOLS = {"run_command", "poll_command", "cancel_command"}
DISCOVERY_TOOLS = {"list_directory", "find_files", "search_text", "read_file", "read_tool_result", "list_symbols"}


def _group_matches(matches):
    files = {}
    for match in matches:
        lines, context, truncated = files.setdefault(match["path"], ({}, {}, set()))
        lines[match["line"]] = match["text"]
        for row in (match, *match.get("context", ())):
            number = row["line"]
            if row is not match:
                context[number] = row["text"]
            if row.get("line_truncated"):
                truncated.add(number)
    groups = []
    for path, (lines, context, truncated) in files.items():
        group = {"path": path, "lines": list(lines.items())}
        nearby = sorted((number, text) for number, text in context.items() if number not in lines)
        if nearby:
            group["context"] = nearby
        if truncated:
            group["truncated_lines"] = sorted(truncated)
        groups.append(group)
    return groups


def _command_observation(result):
    if "complete" not in result:
        return result
    running = not result["complete"]
    has_more = result.get("has_more")
    truncated = result.get("truncated")
    keys = ["ok", "complete", "exit_code", "output", "output_tail", "error_code"]
    if result.get("error_code") not in (None, "COMMAND_FAILED"):
        keys.extend(("error", "next_action", "uncertain", "interrupted", "denied", "declined"))
    if result.get("status") in ("timed_out", "cancelled"):
        keys.append("status")
    if result.get("status") == "timed_out":
        keys.append("timeout")
    if running or has_more or truncated or result.get("skipped_range"):
        keys.append("job_id")
    if running and result.get("purpose") in {"service", "launch"}:
        keys.append("purpose")
    if running or has_more:
        keys.append("next_offset")
    if running and "output_tail" in result:
        keys.append("output_tail_end_offset")
    if has_more:
        keys.append("has_more")
    if truncated:
        keys.extend(("truncated", "omitted_range", "skipped_range"))
    return {key: result[key] for key in keys if key in result and result[key] is not None}


def parse_observation(content):
    """Parse either a JSON tool observation or a <meta-json>\\n<raw-text> observation."""
    if not isinstance(content, str):
        return {}, None
    try:
        value = json.loads(content)
        return (value, None) if isinstance(value, dict) else ({}, None)
    except ValueError:
        head, sep, body = content.partition("\n")
        if not sep:
            return {}, None
        try:
            value = json.loads(head)
        except ValueError:
            return {}, None
        return (value, body) if isinstance(value, dict) else ({}, None)


def _format_text_observation(meta, primary=None, tail=None):
    parts = [part for part in (primary, tail) if isinstance(part, str) and part]
    if not parts:
        return json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    header = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    body = parts[0] if len(parts) == 1 else parts[0] + "\n[... omitted ...]\n" + parts[1]
    return header + "\n" + body


def _clean_command_output(text):
    if not isinstance(text, str) or not text:
        return text
    cleaned = _ANSI_ESCAPE.sub("", text)
    if "\r" in cleaned:
        parts = cleaned.split("\n")
        last = len(parts) - 1
        for i, line in enumerate(parts):
            cr = "\r" if i < last and line.endswith("\r") else ""
            body = line[:-1] if cr else line
            if "\r" in body:
                segments = [seg for seg in body.split("\r") if seg]
                body = segments[-1] if segments else ""
            parts[i] = body + cr
        cleaned = "\n".join(parts)
    return _EXCESS_BLANKS.sub("\n\n", cleaned)


def _project_command(result):
    projected = _command_observation(result)
    if "complete" not in projected:
        return json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    output = _clean_command_output(projected.get("output"))
    tail = _clean_command_output(projected.get("output_tail"))
    if not ((isinstance(output, str) and output) or (isinstance(tail, str) and tail)):
        meta = {k: v for k, v in projected.items() if k not in ("output", "output_tail")}
        return json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    meta = {k: v for k, v in projected.items() if k not in ("output", "output_tail")}
    return _format_text_observation(meta, output, tail)


def _format_search_groups(groups):
    blocks = []
    for group in groups:
        truncated = set(group.get("truncated_lines", ()))
        rows = [(ln, ":", text) for ln, text in group["lines"]]
        rows.extend((ln, "-", text) for ln, text in group.get("context", ()))
        rows.sort(key=lambda row: row[0])
        lines = [group["path"]]
        for ln, sep, text in rows:
            suffix = " [truncated]" if ln in truncated else ""
            lines.append(f"{ln}{sep} {text}{suffix}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _read_file_body(result):
    text = result.get("content")
    return result.pop("content") if isinstance(text, str) and text else None


def _search_text_body(result):
    if isinstance(result.get("matches"), list) and result["matches"]:
        return _format_search_groups(result.pop("matches"))
    if isinstance(result.get("files"), list) and result["files"]:
        return "\n".join(str(p) for p in result.pop("files"))
    return None


def _find_files_body(result):
    if isinstance(result.get("files"), list) and result["files"]:
        return "\n".join(str(p) for p in result.pop("files"))
    return None


def _list_directory_body(result):
    if isinstance(result.get("entries"), list) and result["entries"]:
        entries = result.pop("entries")
        return "\n".join(f'{e["path"]}/' if e.get("type") == "directory" else str(e["path"]) for e in entries)
    return None


def _list_symbols_body(result):
    if isinstance(result.get("symbols"), list) and result["symbols"]:
        symbols = result.pop("symbols")
        return "\n".join(f"{kind} {sym} {start}-{end}" for sym, kind, start, end in symbols)
    return None


_DISCOVERY_BODY = {
    "read_file": _read_file_body,
    "search_text": _search_text_body,
    "find_files": _find_files_body,
    "list_directory": _list_directory_body,
    "list_symbols": _list_symbols_body,
}


def _discovery_body(result, name):
    formatter = _DISCOVERY_BODY.get(name)
    return formatter(result) if formatter else None


def _project_discovery(result, name):
    if name == "search_text" and "matches" in result:
        try:
            result["matches"] = _group_matches(result["matches"])
        except (KeyError, TypeError):
            return None
    if name == "read_file":
        result.pop("offset", None)
        result.pop("mtime_ns", None)
        if not result.get("next_column"):
            result.pop("next_column", None)
    if not result.get("truncated"):
        result.pop("next_offset", None)
        result.pop("truncated", None)
    result.pop("engine", None)
    for key in ("scan_truncated", "skipped_files", "skipped_directories"):
        if not result.get(key):
            result.pop(key, None)
    try:
        body = _discovery_body(result, name)
    except (KeyError, TypeError, ValueError):
        return None
    if body is not None:
        return _format_text_observation(result, body)
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def model_observation(message, name):
    """Project the local observation onto the fields needed by the model."""
    if name not in ALL_EDIT_TOOLS | COMMAND_TOOLS | DISCOVERY_TOOLS:
        return message
    try:
        result = json.loads(message["content"])
    except ValueError:
        return message
    if not isinstance(result, dict):
        return message
    if name in COMMAND_TOOLS:
        return {**message, "content": _project_command(result)}
    if result.get("ok") is not True:
        if name in ALL_EDIT_TOOLS and isinstance(result.get("context"), str) and result["context"]:
            context = result.pop("context")
            return {**message, "content": _format_text_observation(result, context)}
        return message
    if name in ALL_EDIT_TOOLS:
        result.pop("diff", None)
        result.pop("diff_truncated", None)
        return {**message, "content": json.dumps(result, ensure_ascii=False, separators=(",", ":"))}
    projected = _project_discovery(result, name)
    return message if projected is None else {**message, "content": projected}


def estimate_tokens(value) -> int:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return (token_units(text) + 5) // 6


def token_units(text):
    """Sixths of a token, so splitting a stream never rounds each fragment up."""
    if text.isascii():
        return len(text) * 2
    # Basic CJK ideographs cost one estimated token instead of 1.5.
    rest = _HAN.sub("", text)
    han = len(text) - len(rest)
    ascii_bytes = len(rest.encode("ascii", errors="ignore"))
    other_bytes = len(rest.encode("utf-8")) - ascii_bytes
    return han * 6 + ascii_bytes * 2 + other_bytes * 3


def history_tokens(message, name=None):
    """Count visible text and calls, excluding archive and replay metadata."""
    if message["role"] == "tool":
        return estimate_tokens(model_observation(message, name)["content"])
    body = message.get("content") or message.get("refusal") or ""
    calls = message.get("tool_calls")
    return estimate_tokens(body) + (estimate_tokens(calls) if calls else 0)


def _budget_payload(payload):
    """Exclude opaque Base64 encrypted_content from local text token estimates."""
    items = payload.get("input") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return payload
    changed = False
    cleaned = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "reasoning" and "encrypted_content" in item:
            cleaned.append({k: v for k, v in item.items() if k != "encrypted_content"})
            changed = True
        else:
            cleaned.append(item)
    return {**payload, "input": cleaned} if changed else payload


def request_size(messages, schemas, config, *, chars=False):
    """Count normalized messages once, including only replayed reasoning."""
    from .config import Config
    if isinstance(config, Config) and not chars:
        from . import chat, responses
        adapter = responses if config.uses_responses else chat
        return estimate_tokens(_budget_payload(adapter.payload(config, messages, schemas, True)))
    omitted = {"responses_items", "responses_reasoning", "reasoning_source", "native_search", "search_notes", "search_lead"}
    if getattr(config, "provider", None) == "openai" and not getattr(config, "uses_responses", False):
        omitted.add("reasoning_content")
    normalized = [
        {k: v for k, v in msg.items() if k not in omitted}
        if msg["role"] == "assistant" else msg for msg in messages
    ]
    normalized.append(schemas)
    return len(json.dumps(normalized, ensure_ascii=False)) if chars else estimate_tokens(normalized)


def _edit_diagnostics(result, value, limit):
    for key in ("path", "edit_index", "near_line", "candidate_lines", "hunk", "offending_line",
                "expected", "actual", "diagnostics_truncated"):
        if key in value:
            result[key] = value[key]
    for field in ("failed_edits", "failed_hunks"):
        for item in value.get(field, []):
            kept = result.setdefault(field, [])
            kept.append(item)
            if len(json.dumps(result, ensure_ascii=False)) > limit:
                kept.pop()
                result.update(diagnostics_truncated=True,
                              guidance="Read result_ref with read_tool_result before retrying.")
                break


def preview_result(message, limit):
    """Keep call pairing and operational metadata; the archive keeps full text."""
    if message.get("role") != "tool" or len(message["content"]) <= limit:
        return message
    content = message["content"]
    value, body = parse_observation(content)
    keep = ("ok", "error_code", "error", "retryable", "next_action", "guidance", "recent_editors",
            "exit_code", "status", "complete", "job_id", "purpose",
            "elapsed", "timeout", "remaining",
            "partial_write", "applied_files", "uncertain", "interrupted", "denied", "declined", "next_offset",
            "has_more", "output_mode", "omitted_range", "skipped_range", "output_tail_end_offset",
            "next_column", "truncated", "scan_truncated", "skipped_files",
            "skipped_directories", "patch_id", "failed_count", "files_modified", "patch_line", "recovery")
    result = {key: value[key] for key in keep if isinstance(value, dict) and key in value}
    result.update(result_ref=message["tool_call_id"], context_truncated=True)
    if "recovery" in result:
        _edit_diagnostics(result, value, limit)
    else:
        source = body if body is not None else content
        result["preview"] = source[:limit // 2] + "\n[... omitted ...]\n" + source[-limit // 2:]
    bounded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    return {**message, "content": bounded} if len(bounded) < len(content) else message


def usage_counts(usage):
    """Normalize provider usage, preserving the difference between zero and unknown."""
    usage = usage if isinstance(usage, dict) else {}

    def detail(current, alternate, key, fallback=None):
        details = usage.get(current) or usage.get(alternate)
        return details.get(key, fallback) if isinstance(details, dict) else fallback

    counts = {
        "prompt": usage.get("prompt_tokens", usage.get("input_tokens")),
        "completion": usage.get("completion_tokens", usage.get("output_tokens")),
        "cached": detail("prompt_tokens_details", "input_tokens_details", "cached_tokens",
                         usage.get("prompt_cache_hit_tokens")),
        "reasoning": detail("completion_tokens_details", "output_tokens_details", "reasoning_tokens"),
    }
    return {k: v if type(v) is int and v >= 0 else None for k, v in counts.items()}


def add_usage(totals, counts):
    for key, value in counts.items():
        if value is None:
            totals[key + "_missing"] = True
        else:
            totals[key] = totals.get(key, 0) + value


def _observation_key(name, args, result, content):
    try:
        params = json.loads(args)
        if not isinstance(params, dict):
            return None
        if name == "read_file":
            # Different limits can return exactly the same page.
            params = [result.get("path", params.get("path")), params.get("offset", 1),
                      params.get("column", 0)]
        return (name, json.dumps(params, sort_keys=True), content)
    except (ValueError, RecursionError):
        return None


def tool_statistics(messages):
    """Estimate each archived call once, independently of request retries."""
    calls = {}
    queries = {}
    seen = set()
    for item in messages:
        for call in item.get("tool_calls", ()):
            function = call["function"]
            if function["name"] in ("read_file", "search_text"):
                queries[call["id"]] = function["arguments"]
            calls[call["id"]] = {
                "name": function["name"],
                "arguments": estimate_tokens(function["arguments"]),
                "result": 0, "outcome": "unknown",
            }
        if item["role"] != "tool":
            continue
        call = calls[item["tool_call_id"]]
        content = model_observation(item, call["name"])["content"]
        call["result"] = estimate_tokens(content)
        result, _ = parse_observation(item["content"])
        if not result:
            continue
        if _known_outcome(result):
            call["outcome"] = "failed" if result.get("ok") is False else "ok"
            args = queries.pop(item["tool_call_id"], None)
            if args is not None and result.get("ok") is True:
                key = _observation_key(call["name"], args, result, content)
                if key is None:
                    continue
                call["repeat"] = key in seen
                seen.add(key)
    return calls


def _known_outcome(result):
    return (isinstance(result, dict) and type(result.get("ok")) is bool
            and result.get("error_code") != "OUTCOME_UNKNOWN")


def _parse_numbered_lines(body):
    lines = {}
    previous = None
    for raw in body.split("\n"):
        head, sep, rest = raw.partition(": ")
        if not sep or not head.isascii() or not head.isdigit() or len(head) > 10 or head.startswith("0"):
            return None
        number = int(head)
        if previous is not None and number != previous + 1:
            return None
        lines[number] = rest
        previous = number
    return lines or None


def _matching_read_snapshot(seen_reads, path, digest, current_lines):
    for prev_id, prev_digest, prev_lines in seen_reads.get(path, ()):
        if prev_digest == digest:
            return prev_id
        if current_lines and prev_lines and all(
            no in prev_lines and prev_lines[no] == text for no, text in current_lines.items()
        ):
            return prev_id
    return None


def _shared_edge(lines, previous, reverse):
    """Leave two matching lines visible beside any new or edited text."""
    count = 0
    for n in reversed(lines) if reverse else lines:
        if lines[n] != previous.get(n):
            break
        count += 1
    return max(0, count - 2)


def _reuse_edges(projected, meta, body, lines, snapshots):
    """Point only at rows that are fully visible in a single prior tool result."""
    if not snapshots or not lines or len(body) < 1200:
        return None
    best = 0
    for call_id, _, previous in snapshots:
        if not previous:
            continue
        left = _shared_edge(lines, previous, False)
        right = _shared_edge(lines, previous, True)
        if left + right > best:
            best = left + right
            start, end, source = left, len(lines) - right, call_id
    if not best:
        return None
    first = next(iter(lines))
    spans = []
    if start:
        spans.append([first, first + start - 1])
    if end < len(lines):
        spans.append([first + end, first + len(lines) - 1])
    visible = "\n".join(body.split("\n")[start:end])
    updated = dict(meta, reuse_lines=spans, from_call=source,
                   note="Omitted ranges are identical to the indicated earlier read.")
    content = _format_text_observation(updated, visible)
    if len(projected["content"]) - len(content) < 800:
        return None
    return {**projected, "content": content}, visible


def _dedup_read_file(projected, seen_reads, truncated):
    meta, body = parse_observation(projected["content"])
    if (meta.get("ok") is not True or meta.get("next_column")
            or not isinstance(body, str) or len(body) < READ_DEDUP_MIN_CHARS):
        return projected
    path = meta.get("path")
    if not isinstance(path, str) or not path:
        return projected
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    current_lines = _parse_numbered_lines(body)
    prev_id = _matching_read_snapshot(seen_reads, path, digest, current_lines)
    if prev_id is not None:
        pointer = {"ok": True, "path": path, "unchanged_since": prev_id,
                   "note": "Identical to earlier read in active context; reuse that snapshot."}
        if current_lines:
            pointer["lines"] = [next(iter(current_lines)), next(reversed(current_lines))]
        for field in ("total_lines", "next_offset", "truncated", "remaining_headings"):
            if field in meta:
                pointer[field] = meta[field]
        return {**projected, "content": json.dumps(pointer, ensure_ascii=False, separators=(",", ":"))}
    if not truncated:
        snapshots = seen_reads.setdefault(path, [])
        if reuse := _reuse_edges(projected, meta, body, current_lines, snapshots):
            projected, body = reuse
            # Future references must never rely on rows already omitted here.
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            current_lines = _parse_numbered_lines(body)
        snapshots.append((projected["tool_call_id"], digest, current_lines))
    return projected


_PRIVATE_MESSAGE_KEYS = frozenset({
    "reasoning_summary", "summary_seconds", "reply_seconds", "deepseek_thinking",
    "images", "input_images", "runtime_notice", "peer_id", "search_notes", "search_lead",
    "native_search", "requested_skills",
})


def _project_non_tool(item):
    projected = {k: v for k, v in item.items() if k not in _PRIVATE_MESSAGE_KEYS}
    if item["role"] == "user" and item.get("requested_skills"):
        notice = json.dumps(item["requested_skills"], ensure_ascii=False)
        projected["content"] = (projected.get("content") or "") + (
            "\n\nMiniAgent runtime: Requested Skills for this turn (read via read_skill): " + notice
        )
    return projected


def _whole_lines(function):
    try:
        args = json.loads(function.get("arguments", "{}"))
    except (ValueError, TypeError):
        return False
    return isinstance(args, dict) and not args.get("column")


def model_history(messages, preview_count=0, limit=None):
    functions = {}
    seen_reads = {}
    for index, item in enumerate(messages):
        if item["role"] != "tool":
            functions = {call["id"]: call["function"] for call in item.get("tool_calls", ())}
            yield _project_non_tool(item)
        else:
            function = functions.get(item["tool_call_id"], {})
            name = function.get("name")
            stripped = {k: v for k, v in item.items() if k in {"role", "tool_call_id", "content"}}
            projected = model_observation(stripped, name)
            cap = limit
            if index < preview_count:
                old_limit = 600 if name == "poll_command" else 2000
                cap = old_limit if cap is None else min(cap, old_limit)
            will_truncate = cap is not None and len(projected["content"]) > cap
            if name == "read_file" and _whole_lines(function):
                projected = _dedup_read_file(projected, seen_reads, will_truncate)
            yield preview_result(projected, cap) if cap is not None else projected


class PromptCalibration:
    """Reuse a measured input and its reply only while the replay prefix matches."""
    def __init__(self, measurement=None):
        self.measurement = measurement if isinstance(measurement, dict) else {}

    @staticmethod
    def _digest(messages, schemas, config):
        import hashlib
        key = [getattr(config, k, None) for k in ("provider", "base_url", "model", "uses_responses",
                                                 "search_mode", "reasoning_effort", "grammar_mode")]
        return hashlib.sha256(json.dumps([key, messages, schemas], ensure_ascii=False).encode()).hexdigest()

    def observe(self, messages, schemas, config, usage, reply=None):
        counts = usage_counts(usage)
        actual = counts["prompt"]
        if not actual:
            return
        if reply is not None and counts["completion"] is not None:
            messages = [*messages, reply]
            output = counts["completion"]
            replays_reasoning = getattr(config, "uses_responses", False) or getattr(config, "provider", None) == "deepseek"
            if not (reply.get("reasoning_content") and replays_reasoning):
                output -= counts["reasoning"] or 0
            actual += max(0, output)
        self.measurement = dict(count=len(messages), digest=self._digest(messages, schemas, config),
                                measured=actual, local=request_size(messages, schemas, config))

    def adjust(self, size, messages, config, schemas=(), *, compact=False):
        row = self.measurement
        count = row.get("count")
        if type(count) is not int or not 0 < count <= len(messages):
            return size
        if row.get("digest") != self._digest(messages[:count], schemas, config):
            return size
        if any(type(row.get(k)) is not int or row[k] <= 0 for k in ("local", "measured")):
            return size
        # A compact request replaces the tools. Reserve its own schema in full.
        local = request_size(messages[:count], [], config) if compact else row["local"]
        return row["measured"] + max(0, size - local)


def context_usage_key(agent, image_reserve):
    """Cheap structural key for caching Agent.context_usage() across UI redraws."""
    data = agent.session.data
    messages = agent.session.messages
    config = agent.client.config
    schemas = agent.tools.schemas
    measurement = agent.calibration.measurement
    catalog_fn = getattr(agent.tools, "base_skill_catalog", None) or getattr(agent.tools, "skill_catalog", None)
    catalog = catalog_fn() if getattr(agent.tools, "skills", None) and catalog_fn else ""
    changes = getattr(agent.tools, "skill_catalog_changes", None)
    msg_sig = tuple(
        (id(m), len(m["content"]) if isinstance(m.get("content"), str) else id(m.get("content")),
         len(m["tool_calls"]) if isinstance(m.get("tool_calls"), list) else 0)
        if isinstance(m, dict) else id(m)
        for m in messages
    )
    fixed_sig = tuple(
        (id(m), len(m["content"]) if isinstance(m, dict) and isinstance(m.get("content"), str) else id(m))
        for m in agent.fixed
    )
    return (
        msg_sig, fixed_sig,
        data.get("context_start", 0), data.get("context_preview_until", 0),
        data.get("summary", ""), data.get("context_observation", ""), bool(data.get("context_failure")),
        json.dumps(data.get("context_refs"), sort_keys=True) if "context_refs" in data else None,
        getattr(config, "provider", None), getattr(config, "base_url", None), getattr(config, "model", None),
        getattr(config, "uses_responses", None), getattr(config, "search_mode", None),
        getattr(config, "reasoning_effort", None), getattr(config, "grammar_mode", None),
        tuple(s.get("function", {}).get("name") for s in schemas), catalog, tuple(changes()) if changes else (),
        measurement.get("count"), measurement.get("digest"), measurement.get("measured"),
        image_reserve, agent.context_chars, agent.context_tokens,
    )
