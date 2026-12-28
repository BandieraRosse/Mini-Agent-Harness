"""Request-local protocol compatibility. Only explicit HTTP rejections can retry."""
import hashlib
import re
from dataclasses import replace

from .config import DEEPSEEK_OFFICIAL_BASES, PROVIDERS
from .tool_protocol import CUSTOM_TOOLS
from .transport import APIError
from .native_search import OPTION


ENCRYPTED_REASONING = "reasoning.encrypted_content"
VERIFIED_GRAMMAR = {("openai", PROVIDERS["openai"][0], "gpt-6.3-astra")}
_REJECTS_INCLUDE = re.compile(
    r"(?:['\"`]include['\"`]|(?:\.|:\s*|\b(?:parameter|field|property|argument)\s+)include\b)"
    r"|\binclude(?:\s*[:\[]|\s+(?:is\s+(?:not|unsupported|unknown|unrecognized|invalid)|not\s+(?:supported|allowed)))"
)


def _drop_include(payload, option):
    if "include" not in payload:
        return
    kept = [item for item in payload["include"] if item != option]
    if kept:
        payload["include"] = kept
    else:
        payload.pop("include", None)


def _rejects_encrypted_reasoning(detail, payload):
    if ENCRYPTED_REASONING not in payload.get("include", ()):
        return False
    return "encrypted_content" in detail or bool(_REJECTS_INCLUDE.search(detail))


def grammar_tools(config):
    if not config.uses_responses or config.grammar_mode == "off" or not CUSTOM_TOOLS:
        return frozenset()
    if config.grammar_mode == "on" or (config.provider, config.api_base, config.model) in VERIFIED_GRAMMAR:
        return CUSTOM_TOOLS.keys()
    return frozenset()


def grammar_status(config, disabled, available=None):
    names = grammar_tools(config)
    if available is not None:
        names = names & set(available)
    if "grammar" in disabled:
        return "JSON（Grammar 已回退）"
    elif names:
        mode = "Grammar: " + ", ".join(sorted(names))
    else:
        mode = "JSON"
    return f"{config.grammar_mode} → {mode}"


def capability_status(agent, vision, *, compact=False, search_visible=False):
    from .images import supported, audio_route, allows_video
    config = agent.client.config
    disabled = getattr(agent.client, 'disabled', ())
    names = {s['function']['name'] for s in agent.tools.schemas}
    verified = (config.provider, config.api_base, config.model) in VERIFIED_GRAMMAR
    search = '关闭'
    if 'web_search' in names:
        search = config.search_mode
        if config.native_search:
            search = '受审批限制' if agent.client.ask_mode() else '厂商优先'
    audio = audio_route(config, vision)
    video = allows_video(config, vision)
    if compact:
        media = '、'.join(name for name, on in [('图片', supported(config, vision)), ('音频', audio), ('视频', video)] if on)
        network = '' if search_visible else f' · 搜索 {search}'
        return f'编辑 {grammar_status(config, disabled, names)}{network} · 媒体 {media or "关闭"}'
    return (f'编辑格式 {grammar_status(config, disabled, names)} · Responses Grammar 路由'
            f'{"已验证" if verified else "未验证"} · 搜索 {search} · '
            f'图片 {"启用" if supported(config, vision) else "关闭"} · '
            f'音频 {audio or "关闭"} · 视频 {"Chat" if video else "关闭"} · '
            '服务端并行声明未知')


def source(config):
    key = (config.provider, config.api_base, config.model)
    return hashlib.sha256(repr(key).encode()).hexdigest()[:24]


def replayable(message, config):
    origin = message.get("reasoning_source")
    if origin:
        return origin == source(config)
    return config.api_base in DEEPSEEK_OFFICIAL_BASES and message.get("deepseek_thinking") is not False


def _media_route(config, messages):
    from .images import audio_route
    if not config.uses_responses or not config.automatic:
        return config
    urls = [url for msg in messages for url in msg.get('input_images', ())]
    if any(url.startswith('data:video/') for url in urls):
        if any(msg.get('tool_audio_url') for msg in messages):
            raise APIError('视频不能与 Responses 音频工具结果混发。')
        return replace(config, api_mode='chat')
    if any(url.startswith('data:audio/') for url in urls) and audio_route(config, 'on') == 'Chat':
        return replace(config, api_mode='chat')
    return config


def route(config, messages, tools, ask):
    config = _media_route(config, messages)
    if any(t["function"]["name"] == "web_search" for t in tools or ()):
        if config.is_gemini:
            return config
        if config.search_mode == "native" and (ask or not config.uses_responses):
            raise APIError("厂商搜索需要 Responses 且无法逐条审批，请使用 /search auto 或 bing。")
        if ask and config.native_search:
            config = replace(config, search_mode="bing")
    return config


class TextCompactRejected(APIError):
    """Do not remove the no-tools guard on a text compaction retry."""


def prepare(payload, disabled, limit):
    legacy = False
    if limit is not None:
        tools = payload.get('tools', [])
        first = tools[0] if len(tools) == 1 else {}
        legacy = first.get('function', first).get('name') == 'compact_context'
        compact(payload, 'compact_context' if legacy else None, limit)
    options = disabled if legacy else disabled & {'summary', 'sources', 'encrypted_reasoning', 'prompt_cache_key'}
    adapt(payload, options)
    if 'history' in disabled and 'input' in payload:
        payload['reasoning'] = {'effort': 'none'}


def compact(payload, name, limit):
    tool = {"name": name}
    if name is None:
        payload['tool_choice'] = 'none'
    elif "input" in payload:
        payload["tool_choice"] = {"type": "function", **tool}
        payload["reasoning"] = {"effort": "none"}
        _drop_include(payload, ENCRYPTED_REASONING)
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


def _contains_audio(payload):
    for item in payload.get('input', ()):
        parts = item.get('content') or item.get('output')
        if isinstance(parts, list) and any(isinstance(p, dict) and p.get('type') == 'input_audio' for p in parts):
            return True
    return False


def unsupported(error, payload, config, compacting):
    detail = str(error).lower()
    if OPTION in payload.get("include", ()):
        if error.status in (400, 422):
            rejected = rejected_include(detail, payload["include"])
            if rejected:
                return rejected
        if OPTION in detail:
            return None
    if missing_endpoint(error, config, detail):
        return None if _contains_audio(payload) else "chat"
    if compacting and error.status == 400 and "to turn thinking off" in detail and "reasoning" in payload:
        return "reasoning"
    if error.status not in (400, 422) or not any(s in detail for s in (
            "not supported", "unsupported", "does not support", "unknown", "unrecognized", "not allowed", "invalid")):
        return None
    return rejected_option(detail, payload, config, compacting)


def rejected_include(detail, items):
    target = rf"{re.escape(OPTION)}|include\[{items.index(OPTION)}\]"
    if rejects_field(detail, target):
        return "sources"
    if "encrypted_content" not in detail and rejects_field(detail, "include"):
        return "include" if ENCRYPTED_REASONING in items else "sources"
    return None


def rejects_field(detail, target):
    field = rf"\b(?:{target})(?![\w.\[])"
    return bool(re.search(
        r"\b(?:unsupported|unknown|unrecognized|invalid|does not support)"
        r"(?: (?:request )?(?:parameter|field|value|argument|option)(?: supplied)?)?"
        rf"[: '\"`]+{field}|{field}['\"` ]+(?:is )?(?:unsupported|not supported|not allowed)",
        detail))


def rejects_grammar(detail, payload):
    return any(word in detail for word in ("custom", "grammar", "lark")) and any(
            tool.get("type") == "custom" for tool in payload.get("tools", ()))


def _rejected_compacting(detail, payload):
    if "tool_choice" in detail and "tool_choice" in payload:
        return "choice"
    if ("reasoning" in detail or "effort" in detail) and "reasoning" in payload:
        return "reasoning"
    return None


def _rejected_search(detail, payload, config):
    return ("web_search" in detail and config.search_mode == "auto"
            and {"type": config.native_search_tool} in payload.get("tools", ()))


def rejected_option(detail, payload, config, compacting):
    if rejects_grammar(detail, payload):
        return "grammar"
    if compacting and (option := _rejected_compacting(detail, payload)):
        return option
    if "summary" in detail and "summary" in payload.get("reasoning", {}):
        return "summary"
    if _rejected_search(detail, payload, config):
        return "bing"
    if _rejects_encrypted_reasoning(detail, payload):
        return "encrypted_reasoning"
    if "prompt_cache_key" in detail and "prompt_cache_key" in payload:
        return "prompt_cache_key"
    return None


def adapt(payload, disabled):
    if "sources" in disabled:
        _drop_include(payload, OPTION)
    if "summary" in disabled and "reasoning" in payload:
        payload["reasoning"].pop("summary", None)
        if not payload["reasoning"]:
            del payload["reasoning"]
    if "encrypted_reasoning" in disabled:
        _drop_include(payload, ENCRYPTED_REASONING)
    if "prompt_cache_key" in disabled:
        payload.pop("prompt_cache_key", None)
    if "choice" in disabled:
        payload.pop("tool_choice", None)
    if "reasoning" in disabled or "choice" in disabled:
        payload.pop("reasoning", None)


def check_message(message, payload, config):
    declared = {t["name"] for t in payload.get("tools", ()) if t.get("type") == "custom"}
    has_reasoning = bool(message.get("reasoning_content"))
    for item in message.get("responses_items", ()):
        if item.get("type") == "custom_tool_call" and item["name"] not in declared:
            raise APIError("Received an undeclared custom tool call. No tools executed.")
        if item.get("type") == "reasoning":
            has_reasoning = True
    if has_reasoning:
        message["reasoning_source"] = source(config)
    if {"type": config.native_search_tool} in payload.get("tools", ()) and any(
            call["function"]["name"] == "web_search" for call in message.get("tool_calls", ())):
        raise APIError("厂商搜索返回了未声明的本地调用，未执行。可切换 /search bing。")
