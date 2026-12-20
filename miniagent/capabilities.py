"""Request-local protocol compatibility. Only explicit HTTP rejections can retry."""
import hashlib
import os
from dataclasses import replace

from .config import DEEPSEEK_OFFICIAL_BASES
from .transport import APIError


def custom_patch(config):
    # Endpoint opt-in includes the API prefix, so switching providers is conservative.
    return config.uses_responses and os.getenv("MINIAGENT_PATCH_GRAMMAR_BASE") == config.api_base


def source(config):
    key = (config.provider, config.api_base, config.model)
    return hashlib.sha256(repr(key).encode()).hexdigest()[:24]


def replayable(message, config):
    origin = message.get("reasoning_source")
    if origin:
        return origin == source(config)
    return config.api_base in DEEPSEEK_OFFICIAL_BASES and message.get("deepseek_thinking") is not False


def route(config, messages, tools, ask):
    if config.uses_responses and config.automatic and any(
            url.startswith(("data:audio/", "data:video/"))
            for msg in messages for url in msg.get("input_images", ())):
        config = replace(config, api_mode="chat")
    if any(t["function"]["name"] == "web_search" for t in tools or ()):
        if config.is_gemini:
            return config
        if config.search_mode == "native" and (ask or not config.uses_responses):
            raise APIError("厂商搜索需要 Responses 且无法逐条审批，请使用 /search auto 或 bing。")
        if ask and config.native_search:
            config = replace(config, search_mode="bing")
    return config


def compact(payload, name, limit):
    tool = {"name": name}
    if "input" in payload:
        payload["tool_choice"] = {"type": "function", **tool}
        payload["reasoning"] = {"effort": "none"}
    else:
        payload["tool_choice"] = {"type": "function", "function": tool}
        payload.pop("reasoning_effort", None)
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        if key in payload:
            payload[key] = min(payload[key], limit)


def missing_endpoint(error, config, detail):
    if error.status in (404, 405, 501, 400) and config.automatic and config.uses_responses:
        if (not any(term in detail for term in ("model", "tool", "reasoning", "summary", "parameter"))
                and ("responses" in detail or "endpoint" in detail)
                and any(s in detail for s in ("not found", "not supported", "unsupported", "unknown endpoint",
                                               "not implemented", "method not allowed", "does not support"))):
            return True
    return False


def unsupported(error, payload, config, compacting):
    detail = str(error).lower()
    if missing_endpoint(error, config, detail):
        return "chat"
    if compacting and error.status == 400 and "to turn thinking off" in detail and "reasoning" in payload:
        return "reasoning"
    if error.status not in (400, 422) or not any(s in detail for s in (
            "not supported", "unsupported", "does not support", "unknown", "unrecognized", "not allowed", "invalid")):
        return None
    return rejected_option(detail, payload, config, compacting)


def rejects_grammar(detail, payload):
    return any(word in detail for word in ("custom", "grammar", "lark")) and any(
            tool.get("type") == "custom" for tool in payload.get("tools", ()))


def rejected_option(detail, payload, config, compacting):
    if rejects_grammar(detail, payload):
        return "grammar"
    if compacting and "tool_choice" in detail and "tool_choice" in payload:
        return "choice"
    if "summary" in detail and "summary" in payload.get("reasoning", {}):
        return "summary"
    if compacting and ("reasoning" in detail or "effort" in detail) and "reasoning" in payload:
        return "reasoning"
    if ("web_search" in detail and config.search_mode == "auto"
            and {"type": config.native_search_tool} in payload.get("tools", ())):
        return "bing"
    return None


def adapt(payload, disabled):
    if "summary" in disabled and "reasoning" in payload:
        payload["reasoning"].pop("summary", None)
        if not payload["reasoning"]:
            del payload["reasoning"]
    if "choice" in disabled:
        payload.pop("tool_choice", None)
    if "reasoning" in disabled or "choice" in disabled:
        payload.pop("reasoning", None)


def check_message(message, payload, config):
    if any(item.get("type") == "custom_tool_call" for item in message.get("responses_items", ())):
        if not any(t.get("type") == "custom" and t.get("name") == "apply_patch"
                   for t in payload.get("tools", ())):
            raise APIError("Received an undeclared custom patch call. No tools executed.")
    if message.get("reasoning_content"):
        message["reasoning_source"] = source(config)
    if {"type": config.native_search_tool} in payload.get("tools", ()) and any(
            call["function"]["name"] == "web_search" for call in message.get("tool_calls", ())):
        raise APIError("厂商搜索返回了未声明的本地调用，未执行。可切换 /search bing。")
