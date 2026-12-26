"""Non-secret in-memory and disk cache for provider /models discovery."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path

from .config import user_directory

MEMORY_TTL = 600.0
DISK_TTL = 3600.0
DISK_SOFT_TTL = 120.0
MAX_ENTRIES = 16


def cache_key(config, api_key: str) -> str:
    endpoint = config.endpoint.removesuffix("/chat/completions").removesuffix("/responses") + "/models"
    key_id = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    return f"{config.provider}|{endpoint}|{key_id}"


class ModelCache:
    """Cache validated model ID lists per (provider, endpoint, key hash)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._memory: dict[str, tuple[float, list[str]]] = {}
        self._prefetching: set[str] = set()

    @staticmethod
    def _path() -> Path:
        return user_directory() / "model-cache.json"

    def get_memory(self, config, api_key: str, *, ttl: float = MEMORY_TTL) -> list[str] | None:
        key = cache_key(config, api_key)
        with self._lock:
            entry = self._memory.get(key)
            if entry is None:
                return None
            saved_at, models = entry
            if 0 <= time.time() - saved_at < ttl:
                return list(models)
        return None

    def get_disk(self, config, api_key: str, *, ttl: float = DISK_TTL) -> tuple[list[str], float] | tuple[None, None]:
        key = cache_key(config, api_key)
        data = self._read_disk()
        row = data.get(key)
        if not isinstance(row, dict):
            return None, None
        saved_at = row.get("saved_at")
        models = row.get("models")
        if (type(saved_at) not in (int, float) or not isinstance(models, list)
                or not models or not all(isinstance(m, str) and m for m in models)):
            return None, None
        age = time.time() - saved_at
        if not (0 <= age < ttl):
            return None, None
        with self._lock:
            self._memory[key] = (saved_at, list(models))
        return list(models), age

    def put(self, config, api_key: str, models: list[str]) -> None:
        if not models:
            return
        key = cache_key(config, api_key)
        now_ts = time.time()
        clean = list(models)
        with self._lock:
            self._memory[key] = (now_ts, clean)
        self._write_disk(key, now_ts, clean)

    def prefetch(self, config, api_key: str, factory, on_models, *, force: bool = False) -> threading.Thread | None:
        key = cache_key(config, api_key)
        if not force:
            if self.get_memory(config, api_key) is not None:
                return None
            models, age = self.get_disk(config, api_key)
            if models is not None and age is not None:
                on_models(config, models)
                if age < DISK_SOFT_TTL:
                    return None
        with self._lock:
            if key in self._prefetching:
                return None
            self._prefetching.add(key)

        def worker():
            client = None
            try:
                client = factory(config, api_key)
                models = client.list_models()
                if models:
                    self.put(config, api_key, models)
                    on_models(config, models)
            except Exception:
                pass
            finally:
                if client is not None and hasattr(client, "close"):
                    client.close()
                with self._lock:
                    self._prefetching.discard(key)

        thread = threading.Thread(target=worker, name="miniagent-model-prefetch", daemon=True)
        thread.start()
        return thread

    def prefetch_app(self, app, *, force: bool = False) -> threading.Thread | None:
        if not app.connected or app.key is None:
            return None
        from .api import ChatClient
        from .model_menu import model_menu

        def apply(config, available):
            if (config.provider, config.endpoint) == (app.config.provider, app.config.endpoint):
                app.known_models = model_menu(app.config, available)

        return self.prefetch(app.config, app.key, ChatClient, apply, force=force)

    def start_background_tasks(self, app, interactive: bool) -> None:
        if not interactive:
            return
        if not app.args.no_update_check:
            from .updates import start_background_update_check
            start_background_update_check(app.ui)
        if app.ui.editor is not None and app.connected:
            self.prefetch_app(app)

    def refresh(self, app, *, force: bool = False) -> None:
        from .api import APIError
        from .model_menu import model_menu
        config, ui = app.config, app.ui
        try:
            app.connect(saved_only=True)
            if not app.connected:
                return
            if not force and app.key is not None:
                cached = self.get_memory(config, app.key)
                if cached is not None:
                    app.known_models = model_menu(config, cached)
                    return
                if ui.editor is not None:
                    cached, age = self.get_disk(config, app.key)
                    if cached is not None:
                        app.known_models = model_menu(config, cached)
                        if age is not None and age >= DISK_SOFT_TTL:
                            self.prefetch_app(app, force=True)
                        return
            client = app.agent.client
            available = ui.run_action(client.list_models, client=client)
            if app.key is not None:
                self.put(config, app.key, available)
            app.known_models = model_menu(config, available)
        except (APIError, ValueError, OSError) as error:
            ui.notice(f"未能获取模型列表：{error}；可手动输入模型名称。")

    def _read_disk(self) -> dict:
        path = self._path()
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 262_144:
                return {}
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_disk(self, key: str, saved_at: float, models: list[str]) -> None:
        path = self._path()
        try:
            if path.is_symlink() or path.parent.is_symlink():
                return
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            data = self._read_disk()
            data[key] = {"saved_at": saved_at, "models": models}
            if len(data) > MAX_ENTRIES:
                newest = sorted(data.items(), key=lambda item: float(item[1].get("saved_at", 0)), reverse=True)
                data = dict(newest[:MAX_ENTRIES])
            text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
            fd, temp = tempfile.mkstemp(prefix=".model-cache-", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(text)
                os.replace(temp, path)
            finally:
                Path(temp).unlink(missing_ok=True)
        except OSError:
            pass
