"""Interactive connection setup; no model prompts or conversation history involved."""

from dataclasses import replace

from .config import PROVIDERS, load_api_key, save_api_key, key_path


class DisconnectedClient:
    def __init__(self, config):
        self.config = config

    def complete(self, *args, **kwargs):
        raise ValueError("Configure credentials in /settings before sending a request")

    def list_models(self):
        raise ValueError("Configure credentials in /settings before listing models")


def select_source(ui, preferences, current, argument=""):
    provider = argument or ui.choose("选择模型来源", [
        ("deepseek", "DeepSeek API"), ("openai", "OpenAI 兼容 API（GPT、Claude、Gemini 等）"),
    ], default=current.provider)
    if not provider:
        return None
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider; use deepseek or openai")
    saved = preferences.config(provider=provider, timeout=current.timeout)
    if provider == "openai" and ui.tty:
        default_url = PROVIDERS['openai'][0]
        url = ui.ask(f"OpenAI 兼容 API 地址（留空保留 {saved.base_url}；输入 default 恢复内置默认 {default_url}）") or saved.base_url
        if url.strip().lower() == 'default':
            url = default_url
        return replace(saved, base_url=url, api_mode="auto") if url != saved.base_url else saved
    return saved


def credentials(ui, config, workspace, redact, *, edit=False):
    if edit:
        key = ui.ask("API key (hidden)", secret=True)
        from .config import _clean_key
        key = _clean_key(key)
    else:
        key = load_api_key(config, workspace, prompt=lambda label: ui.ask(label, secret=True))
    redact.add(key)
    if edit or not key_path(config).exists():
        choice = ui.choose("保存 API key", [("save", "保存到用户目录，下次自动使用"),
                                               ("memory", "仅本次运行使用")])
        if choice == "save":
            save_api_key(config, key)
    return key
