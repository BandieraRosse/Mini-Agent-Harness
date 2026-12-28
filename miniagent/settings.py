"""Interactive connection setup; no model prompts or conversation history involved."""

from dataclasses import replace

from .input import MenuBack
from .config import _clean_key, PROVIDERS, load_api_key, load_saved_api_key, save_api_key, key_path


def reuse_source(app):
    """Only reuse credentials saved for this exact profile endpoint."""
    if not app.preferences.data.get("provider"):
        return False
    try:
        key = load_saved_api_key(app.config, app.workspace, import_legacy=False)
    except (OSError, ValueError):
        return False
    if not key:
        return False
    app.key, app.connected = key, True
    return True


class DisconnectedClient:
    def __init__(self, config):
        self.config = config

    def complete(self, *args, **kwargs):
        raise ValueError("Configure credentials in /settings before sending a request")

    def list_models(self):
        raise ValueError("Configure credentials in /settings before listing models")


def select_source(ui, preferences, current, argument="", *, back=False):
    default = current.provider
    title = "选择模型来源（更换来源或地址将新建会话）" if back else "选择模型来源"
    while True:
        provider = argument or ui.choose(title, [
            ("deepseek", "DeepSeek API"), ("openai", "OpenAI 兼容 API（GPT、Claude、Gemini 等）"),
        ], default=default, back=back)
        try:
            return _source_config(ui, preferences, current, provider, not argument)
        except MenuBack:
            default = provider


def _source_config(ui, preferences, current, provider, back):
    if not provider:
        return None
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider; use deepseek or openai")
    saved = current if provider == current.provider else replace(
        preferences.config(provider=provider, timeout=current.timeout), grammar_mode=current.grammar_mode,
        image_detail=current.image_detail)
    if provider == "openai" and ui.tty:
        default_url = PROVIDERS['openai'][0]
        url = ui.ask(f"OpenAI 兼容 API 地址（留空保留 {saved.base_url}；输入 default 恢复内置默认 {default_url}）", back=back) or saved.base_url
        if url.strip().lower() == 'default':
            url = default_url
        return replace(saved, base_url=url, api_mode="auto") if url != saved.base_url else saved
    return saved


KEY_OPTIONS = [("memory", "临时保存，仅本次运行使用"), ("save", "保存到用户目录，下次自动使用")]


def edit_key(ui, redact, label="API key"):
    while True:
        key = _clean_key(ui.ask(f"{label} (hidden)", secret=True, back=True))
        redact.add(key)
        try:
            choice = ui.choose(f"保存 {label}", KEY_OPTIONS, default="memory", back=True)
            return key, choice == "save"
        except MenuBack:
            continue


def credentials(ui, config, workspace, redact, *, edit=False):
    if edit:
        key, save = edit_key(ui, redact)
    else:
        key = load_api_key(config, workspace, prompt=lambda label: ui.ask(label, secret=True))
        redact.add(key)
        save = not key_path(config).exists() and ui.choose("保存 API key", KEY_OPTIONS, default="memory") == "save"
    if save:
        save_api_key(config, key)
    return key
