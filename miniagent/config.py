"""Small, explicit configuration. Credentials never become configuration fields."""

from __future__ import annotations

import getpass
import ipaddress
import math
import os
import json
import hashlib
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


DEFAULT_OUTPUT_TOKENS = 32_768
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_RETRY_AFTER = 180

PROVIDERS = {
    "deepseek": ("https://api.deepseek.com", "deepseek-flash", ".deepseek_api_key"),
    "openai": ("https://124.221.221.10:8443/v1", "gpt-6.3-astra", ".openai_api_key"),
}
API_MODES = ("auto", "responses", "chat")
GRAMMAR_MODES = ("auto", "on", "off")
EFFORTS = ("auto", "none", "low", "medium", "high", "xhigh", "max")
DISPLAYS = ("auto", "full", "summary", "off")
SEARCH_MODES = ("auto", "native", "bing", "exa")
DEEPSEEK_OFFICIAL_BASES = frozenset({"https://api.deepseek.com", "https://api.deepseek.com/v1"})
# Legacy files were scoped to official endpoints before the GPT default changed.
LEGACY_KEY_BASE_URLS = {
    "deepseek": "https://api.deepseek.com",
    "openai": "https://api.openai.com/v1",
}
INSTALL_ROOT = Path(__file__).resolve().parent.parent

# Offline candidates and identifiers shared with the model menu.
GPT_MODELS = ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol",
              "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol")
CLIPROXY_SONNET_MODEL = "claude-sonnet-5-5-high"
CLIPROXY_OPUS_MODEL = "claude-opus-5-5-high"
GEMINI_4_MODELS = ("gemini-4-neon-xhigh", "gemini-helium-xhigh", "gemini-4-hydrogen-xhigh",
                   "gemini-4-argon-high", "gemini-4-carbon-high")
GEMINI_MODELS = (*GEMINI_4_MODELS, "gemini-3.8-flash-high", "gemini-3.8-flash-tiered",
                 "gemini-3.5-flash-lite")
LEGACY_GEMINI_MODELS = ("gemini-3.1-flash-lite", "gemini-3-flash")


def user_directory() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "MiniAgent"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "miniagent"


def write_private(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Refusing to write configuration through a symlink")
    fd, temporary = tempfile.mkstemp(prefix=".miniagent-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Preferences:
    """Non-secret connection preferences, independent of install and workspace."""

    def __init__(self):
        self.path = user_directory() / "config.json"
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if (not isinstance(self.data, dict) or not isinstance(self.data.get("provider", "deepseek"), str)
                    or self.data.get("provider", "deepseek") not in {*PROVIDERS, "custom", "chatgpt"}
                    or not isinstance(self.data.get("profiles", {}), dict)):
                raise ValueError()
            # Upgrade old API profiles; subscription credentials are never reused.
            profiles = self.data.get("profiles", {})
            if "custom" in profiles:
                custom = profiles.pop("custom")
                if self.data.get("provider") == "custom" or "openai" not in profiles:
                    profiles["openai"] = custom
            profiles.pop("chatgpt", None)
            if self.data.get("provider") == "custom":
                self.data["provider"] = "openai"
            elif self.data.get("provider") == "chatgpt":
                self.data["provider"] = "deepseek"
            self._validate_profiles(profiles)
            self._validate_terminal()
        except FileNotFoundError:
            self.data = {}
        except (ValueError, TypeError, UnicodeError):
            raise ValueError("Invalid user config.json; repair or rename it before starting MiniAgent") from None

    def _validate_profiles(self, profiles):
        for provider, profile in profiles.items():
            if provider not in PROVIDERS or not isinstance(profile, dict):
                raise ValueError()
            config = self.config(provider)
            # One-time upgrade of the legacy default on existing Luna profiles.
            if (config.uses_responses and provider == "openai" and config.model == "gpt-6-luna"
                    and "efforts" not in profile):
                profile["efforts"] = {config.model: "high"}

    def config(self, provider=None, model=None, base_url=None, timeout=120):
        provider = provider or self.data.get("provider", "deepseek")
        profile = self.data.get("profiles", {}).get(provider, {})
        model = model or profile.get("model")
        return Config(provider=provider, model=model,
                      max_retries=self.data.get("max_retries", DEFAULT_MAX_RETRIES),
                      max_retry_after=self.data.get("max_retry_after"),
                      api_mode=profile.get("api_mode", "auto") if not base_url else "auto",
                      thinking_display=self.data.get("thinking_display", "auto"),
                      search_mode=self.data.get("search_mode", "auto"),
                      reasoning_effort=self.effort(provider, model),
                      base_url=base_url or profile.get("base_url"), timeout=timeout)

    def effort(self, provider, model):
        profile = self.data.get("profiles", {}).get(provider, {})
        levels = profile.get("efforts", {})
        if not isinstance(levels, dict) or any(v not in EFFORTS for v in levels.values()):
            raise ValueError("Invalid effort settings")
        return levels.get(model, "auto")

    def search_enabled(self, override=None):
        if override is not None:
            return override
        return self.data.get("search", True) is True

    def _validate_terminal(self):
        terminal = self.data.get("terminal", {})
        if not isinstance(terminal, dict) or terminal.get("disconnect", "save") not in ("save", "background", "exit"):
            raise ValueError()
        if terminal.get('markdown_mode', 'basic') not in ('basic', 'detailed'):
            raise ValueError()
        for key in ("idle_timeout", "heartbeat"):
            if type(terminal.get(key, 0)) is not int or terminal.get(key, 0) < 0:
                raise ValueError()

    def save_terminal(self, key, value):
        terminal = {**self.data.get("terminal", {}), key: value}
        self._write({**self.data, "terminal": terminal})

    def save_search(self, enabled, mode="auto"):
        self._write({**self.data, "search": enabled, "search_mode": mode})

    def save(self, config):
        profiles = dict(self.data.get("profiles", {}))
        levels = dict(profiles.get(config.provider, {}).get("efforts", {}))
        levels[config.model] = config.reasoning_effort
        profiles[config.provider] = dict(model=config.model, base_url=config.base_url,
                                         api_mode=config.api_mode, efforts=levels)
        data = dict(version=1, provider=config.provider, profiles=profiles,
                    thinking_display=config.thinking_display)
        for key in ("search", "search_mode", "terminal", "max_retries", "max_retry_after"):
            if key in self.data:
                data[key] = self.data[key]
        self._write(data)

    def _write(self, data):
        write_private(self.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        self.data = data


def key_path(config: Config) -> Path:
    # Bind credentials to the exact endpoint; editing a URL never forwards a saved key.
    endpoint = config.endpoint
    if config.uses_responses:
        # Sibling APIs on the same base URL share one credential.
        endpoint = endpoint.removesuffix("/responses") + "/chat/completions"
    suffix = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]
    return user_directory() / "keys" / f"{config.provider}-{suffix}.key"


def save_api_key(config: Config, key: str) -> None:
    # mkdir(parents=True) applies mode only to the last directory, not its parents.
    user_directory().mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(key_path(config), _clean_key(key) + "\n")


def _validate_base_url(value: str) -> str:
    # Do not echo invalid URLs: they can contain a pasted credential.
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        raise ValueError("base_url must be an absolute HTTP(S) URL without whitespace")
    try:
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError("Invalid base_url") from None
    if (not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or "?" in value or "#" in value):
        raise ValueError("base_url must not contain credentials, a query, or a fragment")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("Invalid base_url port")
    local = host.lower() == "localhost"
    try:
        local = local or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ValueError("base_url requires HTTPS; HTTP is allowed only on loopback")
    return value.rstrip("/")


@dataclass(frozen=True)
class Config:
    provider: str = "deepseek"
    model: str | None = None
    base_url: str | None = None
    timeout: float = 120.0
    max_retries: int = DEFAULT_MAX_RETRIES
    max_tokens: int = DEFAULT_OUTPUT_TOKENS
    api_mode: str = "auto"
    reasoning_effort: str = "auto"
    thinking_display: str = "auto"
    search_mode: str = "auto"
    grammar_mode: str = "auto"
    max_retry_after: int | None = None  # Use the session policy unless the user supplied a ceiling.
    image_detail: str = "auto"

    def __post_init__(self) -> None:
        if self.provider not in PROVIDERS:
            raise ValueError("provider must be deepseek or openai")
        self._validate_modes()
        self._validate_connection()
        if self.max_retry_after is not None and (type(self.max_retry_after) is not int or not 0 <= self.max_retry_after <= 3600):
            raise ValueError("max_retry_after must be an integer between 0 and 3600")

    def _validate_modes(self):
        if self.image_detail not in ("auto", "high", "original"):
            raise ValueError("Invalid image detail")
        if self.grammar_mode not in GRAMMAR_MODES:
            raise ValueError("Invalid grammar mode")
        if (self.api_mode not in API_MODES or self.reasoning_effort not in EFFORTS
                or self.thinking_display not in DISPLAYS or self.search_mode not in SEARCH_MODES):
            raise ValueError("Invalid API, reasoning, display or search setting")

    def _validate_connection(self):
        default_url, default_model, _ = PROVIDERS[self.provider]
        model = self.model if self.model is not None else default_model
        base_url = self.base_url if self.base_url is not None else default_url
        if not isinstance(model, str) or not model.strip() or any(c.isspace() for c in model):
            raise ValueError("A model name is required")
        if (isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float))
                or not math.isfinite(self.timeout) or self.timeout <= 0):
            raise ValueError("timeout must be a positive finite number")
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= 5:
            raise ValueError("max_retries must be an integer between 0 and 5")
        if type(self.max_tokens) is not int or self.max_tokens < 1:
            raise ValueError("max_tokens must be a positive integer")
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "base_url", _validate_base_url(base_url))

    @property
    def api_base(self):
        base = str(self.base_url)
        if self.provider == "openai" and not urlsplit(base).path:
            base += "/v1"
        return base.removesuffix("/responses" if base.endswith("/responses") else "/chat/completions")

    @property
    def automatic(self):
        return self.api_mode == "auto" and not self.base_url.endswith(("/responses", "/chat/completions"))

    @property
    def uses_responses(self) -> bool:
        if self.api_mode != "auto":
            return self.api_mode == "responses"
        if not self.automatic:
            return self.base_url.endswith("/responses")
        return self.api_base in {*DEEPSEEK_OFFICIAL_BASES, PROVIDERS["openai"][0], "https://api.openai.com/v1"}

    @property
    def is_gemini(self) -> bool:
        return self.model.lower().startswith("gemini")

    @property
    def is_deepseek_official(self) -> bool:
        return self.api_base in DEEPSEEK_OFFICIAL_BASES

    @property
    def native_search_tool(self) -> str:
        """Server tool type: DeepSeek declares its own tool; OpenAI and Claude gateways use web_search."""
        return "deepseek_web_search" if self.is_deepseek_official else "web_search"

    @property
    def native_search(self):
        if self.is_gemini:
            return False
        return self.uses_responses and (self.search_mode == "native" or (
            self.search_mode == "auto" and self.api_base in (
                PROVIDERS["openai"][0], "https://api.openai.com/v1", *DEEPSEEK_OFFICIAL_BASES)))

    @property
    def endpoint(self) -> str:
        return self.api_base + ("/responses" if self.uses_responses else "/chat/completions")


def _clean_key(value: str) -> str:
    key = value.strip()
    if not key or any(c.isspace() or ord(c) < 33 or ord(c) > 126 for c in key):
        raise ValueError("API key must be a nonempty single line of printable ASCII")
    return key


def load_exa_key():
    if value := os.environ.get("EXA_API_KEY"):
        return _clean_key(value)
    try:
        return _clean_key((user_directory() / "keys" / "exa.key").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def load_saved_api_key(config: Config, workspace: Path, *, import_legacy=True) -> str | None:
    """User keys first; import legacy default-provider files once, never overwrite."""
    filename = PROVIDERS[config.provider][2]
    target = key_path(config)
    paths = [target]
    if import_legacy and config.provider == "openai":
        # Old custom keys remain bound to precisely the same endpoint.
        paths.append(target.with_name(target.name.replace("openai-", "custom-", 1)))
    if import_legacy and config.base_url == LEGACY_KEY_BASE_URLS[config.provider]:
        paths.extend(directory / filename for directory in
                     dict.fromkeys((Path(workspace).resolve(), INSTALL_ROOT.resolve())))
    for path in paths:
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                value = handle.read(8193)
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            raise ValueError(f"Unable to read {filename}; check the key file and permissions") from None
        if len(value) > 8192:
            raise ValueError(f"{filename} is too large to be an API key")
        key = _clean_key(value)
        if path != target:
            save_api_key(config, key)
        return key
    return None


def load_api_key(config: Config, workspace: Path, *, prompt=None) -> str:
    saved = load_saved_api_key(config, workspace)
    if saved is not None:
        return saved
    target = key_path(config)
    try:
        if prompt is not None:
            return _clean_key(prompt(f"{config.provider} API key (hidden)"))
        # getpass otherwise falls back to visible stdin when no TTY is available.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return _clean_key(getpass.getpass(f"{config.provider} API key (hidden): "))
    except getpass.GetPassWarning:
        raise ValueError(f"Hidden input is unavailable; configure credentials in /settings or create {target}") from None
    except EOFError:
        raise ValueError(f"No API key available; configure credentials in /settings or create {target}") from None
