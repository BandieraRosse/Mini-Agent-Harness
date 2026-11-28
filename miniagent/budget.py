"""Provider-independent context budgeting; estimates are not exact tokenization."""

import json
import math

CONTEXT_TOKENS = 256_000
EDIT_TOOLS = {"create_file", "replace_text", "apply_patch"}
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


def model_observation(message, name):
    """Project the local observation onto the fields needed by the model."""
    if name not in EDIT_TOOLS | COMMAND_TOOLS | DISCOVERY_TOOLS:
        return message
    try:
        result = json.loads(message["content"])
    except ValueError:
        return message
    if not isinstance(result, dict) or result.get("ok") is not True:
        return message
    if name in EDIT_TOOLS:
        result.pop("diff", None)
        result.pop("diff_truncated", None)
    elif name in COMMAND_TOOLS:
        if not result.get("output_limit_reached"):
            for key in ("captured_bytes", "head_end_offset", "tail_start_offset", "dropped_bytes", "output_limit_reached"):
                result.pop(key, None)
        if name == "poll_command":
            result.pop("cwd", None)
    else:
        if name == "search_text" and "matches" in result:
            try:
                result["matches"] = _group_matches(result["matches"])
            except (KeyError, TypeError):
                return message
        if name == "read_file":
            result.pop("offset", None)
            if not result.get("next_column"):
                result.pop("next_column", None)
        if not result.get("truncated"):
            result.pop("next_offset", None)
        for key in ("scan_truncated", "skipped_files", "skipped_directories"):
            if not result.get(key):
                result.pop(key, None)
    return {**message, "content": json.dumps(result, ensure_ascii=False, separators=(",", ":"))}


def estimate_tokens(value) -> int:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    ascii_bytes = len(text.encode("ascii", errors="ignore"))
    other_bytes = len(text.encode("utf-8")) - ascii_bytes
    return math.ceil(ascii_bytes / 3 + other_bytes / 2)


def preview_result(message, limit):
    """Keep call pairing and operational metadata; the archive keeps full text."""
    if message.get("role") != "tool" or len(message["content"]) <= limit:
        return message
    content = message["content"]
    try:
        value = json.loads(content)
    except ValueError:
        value = {}
    keep = ("ok", "error_code", "error", "retryable", "next_action", "guidance",
            "exit_code", "status", "complete", "job_id", "purpose",
            "elapsed", "timeout", "remaining",
            "partial_write", "applied_files", "uncertain", "interrupted", "denied", "declined", "next_offset",
            "has_more", "output_mode", "next_column", "truncated", "scan_truncated", "skipped_files",
            "skipped_directories")
    result = {key: value[key] for key in keep if isinstance(value, dict) and key in value}
    result.update(result_ref=message["tool_call_id"], context_truncated=True,
                  preview=content[:limit // 2] + "\n[... omitted ...]\n" + content[-limit // 2:])
    bounded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    return {**message, "content": bounded} if len(bounded) < len(content) else message
