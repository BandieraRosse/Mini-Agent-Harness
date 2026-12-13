"""Shared completion validation and per-request stream callbacks."""
from dataclasses import dataclass
from typing import Any, Callable

from .transport import APIError
from .messages import MARKERS, classify


@dataclass
class Callbacks:
    text: Callable | None
    tool: Callable | None
    summary: Callable | None
    thinking: Callable | None
    reasoning: Callable | None


# A gateway can report stop or tool_calls while Gemini reports an abnormal end.
_NATIVE_FAILURE_REASONS = frozenset({
    "finish_reason_unspecified", "safety", "content_filter", "recitation", "language",
    "other", "blocklist", "prohibited_content", "spii", "malformed_function_call",
    "image_safety", "image_prohibited_content", "image_other", "no_image",
    "image_recitation", "unexpected_tool_call", "too_many_tool_calls",
    "missing_thought_signature", "malformed_response", "escalation",
    "pup_limited_disabled", "continuation",
})


def _phase_fields(found, path, value):
    """Record only allowlisted field locations, never values or arbitrary keys."""
    if found is not None and isinstance(value, dict):
        for field in ("phase", "end_turn"):
            if value.get(field) is not None:
                found.add(f"{path}.{field}")


def _validate_finish(choice):
    reason = choice.get("finish_reason")
    native_reason = choice.get("native_finish_reason")
    if native_reason is not None and not isinstance(native_reason, str):
        raise APIError("API returned an invalid native finish reason")
    native_reason = (native_reason or "").strip().lower()
    if reason in ("length", "max_tokens") or native_reason in ("length", "max_tokens"):
        raise APIError("Model output reached its token limit; no tool calls were accepted")
    if reason not in ("stop", "tool_calls") or native_reason in _NATIVE_FAILURE_REASONS:
        raise APIError("Model response did not finish successfully; no tool calls were accepted")


def _validate_message(message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise APIError("API response has no valid assistant message")
    if message.get("content") is not None and not isinstance(message["content"], str):
        raise APIError("API assistant content must be text")
    for field in ("refusal", "reasoning_content", "reasoning_summary"):
        if message.get(field) is not None and not isinstance(message[field], str):
            raise APIError("API assistant metadata must be text")


def _validate_calls(message, reason):
    calls = message.get("tool_calls") or []
    if not isinstance(calls, list) or len(calls) > 128:
        raise APIError("API returned an invalid tool call list")
    if bool(calls) != (reason == "tool_calls"):
        raise APIError("API tool calls do not match the completion finish reason")
    ids: set[str] = set()
    for call in calls:
        if not isinstance(call, dict):
            raise APIError("API returned a malformed tool call")
        function = call.get("function")
        call_id = call.get("id")
        if (not isinstance(call_id, str) or not call_id or call_id in ids
                or call.get("type") != "function" or not isinstance(function, dict)
                or not isinstance(function.get("name"), str) or not function["name"]
                or not isinstance(function.get("arguments"), str)):
            raise APIError("API returned incomplete or duplicate tool call metadata")
        ids.add(call_id)


def _validate_completion(result: Any, *, phase_fields=None, transport=None) -> dict:
    """Reject incomplete transport/envelopes; argument semantics belong to the tool layer."""
    if not isinstance(result, dict) or not isinstance(result.get("choices"), list):
        raise APIError("API response has no valid choices")
    if len(result["choices"]) != 1 or not isinstance(result["choices"][0], dict):
        raise APIError("API must return exactly one completion choice")
    choice = result["choices"][0]
    _validate_finish(choice)
    reason = choice["finish_reason"]
    message = choice.get("message")
    _validate_message(message)
    _validate_calls(message, reason)
    try:
        choice["message"] = classify(message, choice.get("end_turn"))
    except ValueError as exc:
        raise APIError(str(exc)) from None
    if phase_fields is not None:
        if transport == "chat/json":
            _phase_fields(phase_fields, "response", result)
            _phase_fields(phase_fields, "choice", choice)
            _phase_fields(phase_fields, "message", message)
        result["phase_diagnostic"] = {
            "transport": transport,
            "finish_reason": reason,
            "fields": sorted(phase_fields),
            "body_marker": any(marker in (message.get("content") or "") for marker in MARKERS),
            "body_marker_used": choice["message"].get("content") != message.get("content"),
        }
    return result
