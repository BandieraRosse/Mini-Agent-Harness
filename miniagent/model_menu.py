"""Exact model IDs for the built-in CLIProxy gateway. Order is the menu order."""
from .input import MenuBack
from .config import (CLIPROXY_OPUS_MODEL, CLIPROXY_SONNET_MODEL,
                     GEMINI_MODELS, GPT_MODELS, LEGACY_GEMINI_MODELS, PROVIDERS)

SWITCH_SOURCE = object()  # Not a model ID, even on a custom gateway.
NEW = "新增模型"
EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")
EFFORT_ORDER = ("auto", *EFFORT_SUFFIXES)
EFFORT_LABELS = {
    "auto": "跟随模型默认",
    "none": "关闭",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "超高",
    "max": "最高（耗时/消耗高）",
}
DEEPSEEK_EFFORTS = ("auto", "none", "low", "high", "max")
OPENAI_ALL_EFFORTS = ("auto", "none", "low", "medium", "high", "xhigh", "max")
GPT_REASONING_MODELS = frozenset({"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-astra"})
GPT_OPTIONAL_REASONING_MODELS = frozenset({"gpt-6-sol", "gpt-6-luna"})
GEMINI_HIGH_DEFAULT_PREFIXES = ("gemini-4-neon", "gemini-helium", "gemini-4-hydrogen")
GEMINI_MEDIUM_DEFAULT_PREFIXES = ("gemini-4-carbon", "gemini-4-argon", "gemini-3.8-flash")
FIXED_GROUPS = frozenset({"专用模型", "已下线"})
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


def split_effort_suffix(model):
    for level in EFFORT_SUFFIXES:
        suffix = "-" + level
        if model.endswith(suffix) and len(model) > len(suffix):
            return model[:-len(suffix)], level
    return model, None


def _family_key(model, all_ids, base_counts):
    base, level = split_effort_suffix(model)
    if level is None:
        return model, "auto"
    if (model.lower().startswith(("gemini-", "claude-"))
            or base in all_ids or base_counts.get(base, 0) > 1):
        return base, level
    return model, "auto"


def model_families(config, menu):
    """Collapse gateway effort-suffix variants into one base entry while keeping order."""
    if not _gateway(config):
        return {name: (group, {"auto": name}) for name, group in menu.items()}
    all_ids = set(menu)
    base_counts = {}
    for name in menu:
        base, level = split_effort_suffix(name)
        if level is not None:
            base_counts[base] = base_counts.get(base, 0) + 1
    grouped = {}
    for name, group in menu.items():
        base, level = _family_key(name, all_ids, base_counts)
        if base not in grouped:
            grouped[base] = [group, {}]
        grouped[base][1][level] = name
    families = {}
    for base, (group, variants) in grouped.items():
        if len(variants) == 1:
            only_level, only_id = next(iter(variants.items()))
            families[only_id] = (group, {only_level: only_id})
        else:
            families[base] = (group, variants)
    return families


def _supports_effort(model, group):
    if group in FIXED_GROUPS:
        return False
    lower = model.lower()
    return not (lower.startswith("claude-haiku-") or lower.endswith(("-flash-lite", "-thinking")))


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


def _menu_label(name, group, variants, current_model):
    current_level = next((lvl for lvl, real in variants.items() if real == current_model), None)
    suffix = ""
    if current_level is not None:
        suffix = f"（当前 · {current_level}）" if len(variants) > 1 and current_level != "auto" else "（当前）"
    return name + ("  NEW" if group == NEW else "") + suffix, current_level is not None


def choose_model(ui, config, menu, *, families=None):
    choice, manual = _model_list(ui, config, menu, families, None, allow_source=False)
    return ui.ask("模型名称") if choice == manual else choice


def _model_list(ui, config, menu, families, selected, *, allow_source):
    if families is None:
        families = model_families(config, menu)
    manual = "__miniagent_manual_model__"
    if manual in families or manual == config.model:
        manual = object()
    options, headings = [], {}
    if allow_source:
        options.append((SWITCH_SOURCE, "切换 API 来源 / 编辑网关地址…"))
    previous = ""
    default = config.model
    matched_current = False
    for name, (group, variants) in families.items():
        if group != previous:
            headings[len(options)] = group
            previous = group
        label, is_current = _menu_label(name, group, variants, config.model)
        if is_current:
            matched_current = True
            default = name
        options.append((name, label))
    if not matched_current:
        if headings:
            headings[len(options)] = "其他"
        options.append((config.model, config.model + "（当前，列表未返回）"))
    if headings:
        headings[len(options)] = "手动选择"
    options.append((manual, "输入其他模型名称…"))
    choice = ui.choose(f"模型 · {config.provider}", options, headings=headings, default=selected or default)
    return choice, manual


def effort_levels(config, model):
    """Return interactive effort choices for parameter-controlled models."""
    if config.provider == "deepseek":
        return DEEPSEEK_EFFORTS
    lower = model.lower()
    if lower in GPT_REASONING_MODELS:
        levels = ("auto", "low", "medium", "high", "xhigh", "max")
        return levels if config.uses_responses else levels[:-1]
    if lower in GPT_OPTIONAL_REASONING_MODELS:
        return OPENAI_ALL_EFFORTS if config.uses_responses else OPENAI_ALL_EFFORTS[:-1]
    return OPENAI_ALL_EFFORTS


def _auto_effort_note(config, model):
    if config.provider == "deepseek":
        return "默认 high"
    lower = model.lower()
    if lower in GPT_REASONING_MODELS or lower in GPT_OPTIONAL_REASONING_MODELS:
        return "默认 medium"
    if lower.startswith(GEMINI_HIGH_DEFAULT_PREFIXES):
        return "通常 high"
    if lower.startswith(GEMINI_MEDIUM_DEFAULT_PREFIXES):
        return "通常 medium"
    return ""


def choose_effort(ui, config, model, current, *, levels=None):
    explicit = levels is not None
    if not explicit:
        levels = effort_levels(config, model)
    auto_note = _auto_effort_note(config, model)
    options = []
    for value in levels:
        label = EFFORT_LABELS[value]
        if value == "auto" and auto_note:
            label = f"{label}（{auto_note}）"
        options.append((value, f"{label} · {value}"))
    title = f"思考档位 · {model}" if explicit else f"思考档位 · {model}（实际支持取决于接口）"
    default = current if current in levels else ("auto" if "auto" in levels else levels[0])
    return ui.choose(title, options, default=default, back=True)


def pick_model(ui, config, menu, saved_effort, *, allow_source=True, selected=None):
    """Return a model/effort pair, SWITCH_SOURCE, or None on cancellation."""
    families = model_families(config, menu)
    while True:
        selected, manual = _model_list(ui, config, menu, families, selected, allow_source=allow_source)
        if selected is SWITCH_SOURCE:
            return SWITCH_SOURCE
        try:
            if selected == manual:
                return _manual_model(ui, config, families, saved_effort)
            return _pick_effort(ui, config, families, selected, saved_effort)
        except MenuBack:
            continue


def _manual_model(ui, config, families, saved_effort):
    while True:
        name = ui.ask("模型名称", back=True)
        try:
            return _pick_effort(ui, config, families, name, saved_effort)
        except MenuBack:
            continue


def _pick_effort(ui, config, families, choice, saved_effort):
    if not choice:
        return None
    entry = families.get(choice)
    if entry is not None:
        group, variants = entry
        has_suffix = any(level in EFFORT_SUFFIXES for level in variants)
        if has_suffix:
            if len(variants) == 1:
                return next(iter(variants.values())), "auto"
            levels = tuple(level for level in EFFORT_ORDER if level in variants)
            current = next((lvl for lvl, real in variants.items() if real == config.model), None)
            level = choose_effort(ui, config, choice, current, levels=levels)
            if not level:
                return None
            return variants[level], "auto"
        if not _supports_effort(choice, group):
            return choice, "auto"
    effort = choose_effort(ui, config, choice, saved_effort(choice))
    if not effort:
        return None
    return choice, effort


def thinking_options(app):
    """Map only the active model's available levels to /model arguments."""
    config = app.config
    model = config.model
    families = model_families(config, {model: '', **app.known_models})
    for group, variants in families.values():
        if model not in variants.values():
            continue
        if variants.keys() != {'auto'}:
            current = next(k for k, v in variants.items() if v == model)
            return current, {k: f'{variants[k]} auto' for k in EFFORT_ORDER if k in variants}
        if not _supports_effort(model, group):
            raise ValueError('当前模型不支持调整思考档位。')
        return config.reasoning_effort, {k: f'{model} {k}' for k in effort_levels(config, model)}
    raise ValueError('找不到当前模型的思考档位。')


def thinking(app, argument, *, live=None, picker=None):
    current, levels = thinking_options(app)
    if not argument:
        title = f'思考档位 · {app.ui._safe(app.config.model)}'
        options = [(k, f'{EFFORT_LABELS[k]} · {k}' + ('（当前）' if k == current else '')) for k in levels]
        if picker:
            return picker(title, options, lambda k: live(app, levels[k]),
                          index=list(levels).index(current) if current in levels else 0)
        if app.ui.browser:
            return app.ui.notice(f'当前档位 {current} · 可选：' + ' / '.join(levels))
        argument = app.ui.choose(title, options, default=current)
        if not argument:
            return
    if argument not in levels:
        raise ValueError('用法：/thinking [' + '|'.join(levels) + ']')
    if live:
        return live(app, levels[argument])
    app.change_model(levels[argument])


def resolve_model_argument(config, menu, model, effort):
    """Map `/model <base> <effort>` to a gateway suffix variant when applicable."""
    effort = effort.strip()
    if not _gateway(config):
        return model, effort
    families = model_families(config, menu)
    if effort:
        entry = families.get(model)
        if entry is not None and effort in entry[1] and any(lvl in EFFORT_SUFFIXES for lvl in entry[1]):
            return entry[1][effort], "auto"
        return model, effort
    _, level = split_effort_suffix(model)
    if level is not None and (model in menu or model.lower().startswith(("gemini-", "claude-"))):
        return model, "auto"
    return model, effort
