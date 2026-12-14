"""Provider-independent context budgeting; estimates are not exact tokenization."""

import json
import math
import re

_HAN = re.compile(r"[\u4e00-\u9fff]+")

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


def model_observation(message, name):
    """Project the local observation onto the fields needed by the model."""
    if name not in EDIT_TOOLS | COMMAND_TOOLS | DISCOVERY_TOOLS:
        return message
    try:
        result = json.loads(message["content"])
    except ValueError:
        return message
    if not isinstance(result, dict):
        return message
    if name in COMMAND_TOOLS:
        result = _command_observation(result)
    elif result.get("ok") is not True:
        return message
    elif name in EDIT_TOOLS:
        result.pop("diff", None)
        result.pop("diff_truncated", None)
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
    if text.isascii():
        return math.ceil(len(text) / 3)
    # Basic CJK ideographs cost one estimated token instead of 1.5.
    rest = _HAN.sub("", text)
    han = len(text) - len(rest)
    ascii_bytes = len(rest.encode("ascii", errors="ignore"))
    other_bytes = len(rest.encode("utf-8")) - ascii_bytes
    return han + math.ceil(ascii_bytes / 3 + other_bytes / 2)


def history_tokens(message, name=None):
    """Count visible text and calls, excluding archive and replay metadata."""
    if message["role"] == "tool":
        return estimate_tokens(model_observation(message, name)["content"])
    body = message.get("content") or message.get("refusal") or ""
    calls = message.get("tool_calls")
    return estimate_tokens(body) + (estimate_tokens(calls) if calls else 0)


def request_size(messages, schemas, config, *, chars=False):
    """Count normalized messages once, including only replayed reasoning."""
    omitted = {"responses_items", "responses_reasoning"}
    if getattr(config, "provider", None) == "openai" and not getattr(config, "uses_responses", False):
        omitted.add("reasoning_content")
    normalized = [
        {k: v for k, v in msg.items() if k not in omitted}
        if msg["role"] == "assistant" else msg for msg in messages
    ]
    normalized.append(schemas)
    return len(json.dumps(normalized, ensure_ascii=False)) if chars else estimate_tokens(normalized)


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
            "has_more", "output_mode", "omitted_range", "skipped_range", "output_tail_end_offset",
            "next_column", "truncated", "scan_truncated", "skipped_files",
            "skipped_directories")
    result = {key: value[key] for key in keep if isinstance(value, dict) and key in value}
    result.update(result_ref=message["tool_call_id"], context_truncated=True,
                  preview=content[:limit // 2] + "\n[... omitted ...]\n" + content[-limit // 2:])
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
        try:
            result = json.loads(content)
        except ValueError:
            continue
        if isinstance(result, dict) and result.get("error_code") != "OUTCOME_UNKNOWN":
            call["outcome"] = "failed" if result.get("ok") is False else "ok"
            args = queries.pop(item["tool_call_id"], None)
            if args is not None and result.get("ok") is True:
                key = _observation_key(call["name"], args, result, content)
                if key is None:
                    continue
                call["repeat"] = key in seen
                seen.add(key)
    return calls


class PromptCalibration:
    """Adjust only an unchanged text prefix measured by this client's last request."""
    def __init__(self):
        self.samples = 0

    @staticmethod
    def _key(config):
        return tuple(getattr(config, k, None) for k in ("provider", "base_url", "model", "uses_responses"))

    @staticmethod
    def _digest(messages):
        import hashlib
        return hashlib.sha256(json.dumps(messages, ensure_ascii=False).encode()).digest()

    def observe(self, messages, schemas, config, usage):
        actual = usage_counts(usage)["prompt"]
        if not actual:
            return
        total = request_size(messages, schemas, config)
        if total < 4096:
            return
        ratio = actual / total
        if self.samples and self.key == self._key(config):
            self.ema = 0.8 * self.ema + 0.2 * ratio
        else:
            self.samples, self.ema = 0, ratio
        self.samples += 1
        self.key = self._key(config)
        self.count, self.digest = len(messages), self._digest(messages)
        self.prefix = request_size(messages, [], config)
        # Charge the entire previous prompt (including tools) against the prefix.
        self.measured = max(actual, math.ceil(total * self.ema))

    def adjust(self, size, messages, config):
        if self.samples < 3 or self.key != self._key(config) or len(messages) < self.count:
            return size
        if self.digest != self._digest(messages[:self.count]):
            return size
        # Keep 15% headroom and never discount more than half the prefix.
        return size - self.prefix + max(self.prefix // 2, math.ceil(self.measured * 1.15))
