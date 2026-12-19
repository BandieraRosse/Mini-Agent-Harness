"""Exact model IDs for the built-in CLIProxy gateway. Order is the menu order."""
from .config import (CLIPROXY_OPUS_MODEL, CLIPROXY_SONNET_MODEL,
                     GEMINI_MODELS, GPT_MODELS, LEGACY_GEMINI_MODELS, PROVIDERS)

NEW = "新增模型"
DISCOVERY_ONLY = {"gemini-4-argon-high", "gemini-3.8-flash-high"}
OFFLINE_GEMINI = tuple(name for name in GEMINI_MODELS if name not in DISCOVERY_ONLY)
MODEL_GROUPS = (
    ("ChatGPT · 最新代", ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol")),
    ("Gemini · 最新代", (
        "gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-neon-medium",
        "gemini-4-neon-low", "gemini-4-neon",
        "gemini-helium-xhigh", "gemini-helium-high", "gemini-helium-medium",
        "gemini-helium-low", "gemini-helium",
        "gemini-helium-tiered-xhigh", "gemini-helium-tiered-high",
        "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-low", "gemini-4-hydrogen",
        "gemini-4-hydrogen-tiered-xhigh", "gemini-4-hydrogen-tiered-high",
        "gemini-4-argon-high",
        "gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low",
        "gemini-4-carbon")),
    ("Claude · 最新代", (
        CLIPROXY_OPUS_MODEL, "claude-opus-5-5-medium", "claude-opus-5-5-low", "claude-opus-5-5",
        CLIPROXY_SONNET_MODEL, "claude-sonnet-5-5-medium", "claude-sonnet-5-5-low", "claude-sonnet-5-5",
        "claude-haiku-5-5", "claude-fable-5-2")),
    ("ChatGPT · 上一代", ("gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-astra", "gpt-6-sol",
                        "gpt-6-luna", "gpt-6-chat-thinking")),
    ("Gemini · 上一代", ("gemini-3.8-flash-high", "gemini-3.8-flash-tiered", "gemini-3.8-flash",
                       "gemini-3.5-flash-lite")),
    ("Claude · 上一代", ("claude-opus-5", "claude-sonnet-5", "claude-fable-5-1", "claude-fable-5")),
    ("历史模型", (
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-oss-120b-medium",
        *LEGACY_GEMINI_MODELS,
        "gemini-2.5-flash-thinking", "gemini-2.5-flash", "gemini-2.5-flash-lite",
        "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6-thinking", "claude-opus-4-6",
        "claude-opus-4-5-20251101", "claude-sonnet-4-5-20250929", "claude-haiku-4-5-20251001",
        "claude-opus-4-1-20250805", "claude-opus-4-20250514", "claude-sonnet-4-20250514",
        "claude-3-7-sonnet-20250219", "claude-3-5-haiku-20241022")),
    ("专用模型", (
        "gpt-image-2.6", "gpt-image-2.6-sunburst", "gpt-image-2.6-flare",
        "gpt-image-2.5", "gpt-image-2.5-sunburst", "gpt-image-2.5-flare",
        "gpt-image-2", "gpt-image-1.5",
        "gemini-nano-banana-3", "paper-volcano-eap", "gemini-3.1-flash-image",
        "codex-auto-review", "gemini-pro-orchestrator-neon", "gemini-pro-orchestrator-g1-pro",
        "gemini-4-hydrogen-sonar", "tab_flash_lite_preview", "tab_jump_flash_lite_preview")),
    ("已下线", ("claude-sonnet-4-6",)),
)
KNOWN = {name: group for group, names in MODEL_GROUPS for name in names}


def _gateway(config):
    base = config.endpoint.removesuffix("/chat/completions").removesuffix("/responses")
    return config.provider == "openai" and base == PROVIDERS["openai"][0]


def _vendor(name):
    prefix = name.lower().partition("-")[0]
    return {"gpt": 0, "gemini": 1, "claude": 2}.get(prefix, 3), name


def model_menu(config, available=None):
    """Return an ordered ID-to-heading mapping, also used for slash completion."""
    gateway = _gateway(config)
    offline = available is None
    if offline:
        available = [config.model]
        if config.provider == "deepseek":
            available.extend(("deepseek-flash", "deepseek-v4-pro"))
        if config.provider == "openai":
            available.extend((*GPT_MODELS, *OFFLINE_GEMINI, *LEGACY_GEMINI_MODELS))
        if gateway:
            available.extend((CLIPROXY_OPUS_MODEL, CLIPROXY_SONNET_MODEL))
    if not gateway:
        return dict.fromkeys(available, "")
    ids = set(available)
    unknown = () if offline else sorted(ids - KNOWN.keys(), key=_vendor)
    menu = dict.fromkeys(unknown, NEW)
    menu.update((name, group) for name, group in KNOWN.items() if name in ids)
    if offline and config.model not in menu:
        menu[config.model] = "其他"
    return menu


def choose_model(ui, config, menu):
    manual = "__miniagent_manual_model__"
    if manual in menu or manual == config.model:
        manual = object()
    options, headings = [], {}
    previous = ""
    for name, group in menu.items():
        if group != previous:
            headings[len(options)] = group
            previous = group
        label = name + ("  NEW" if group == NEW else "") + ("（当前）" if name == config.model else "")
        options.append((name, label))
    if config.model not in menu:
        if headings:
            headings[len(options)] = "其他"
        options.append((config.model, config.model + "（当前，列表未返回）"))
    if headings:
        headings[len(options)] = "手动选择"
    options.append((manual, "输入其他模型名称…"))
    choice = ui.choose(f"模型 · {config.provider}", options, headings=headings, default=config.model)
    return ui.ask("模型名称") if choice == manual else choice


def choose_effort(ui, config, model, current):
    labels = {"auto": "跟随模型默认", "none": "关闭", "low": "低", "medium": "中",
              "high": "高", "xhigh": "超高", "max": "最高"}
    levels = (("auto", "none", "low", "high", "max") if config.provider == "deepseek"
              else ("auto", "none", "low", "medium", "high", "xhigh"))
    options = [(value, f"{labels[value]} · {value}") for value in levels]
    return ui.choose(f"思考档位 · {model}（实际支持取决于接口）", options,
                     default=current if current in levels else "auto")
