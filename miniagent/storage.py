"""Per-user state. Reading a location never creates it."""
import hashlib
import json
import os
from pathlib import Path
import re

from .config import user_directory, write_private


def home():
    custom = os.environ.get("MINIAGENT_HOME")
    if custom:
        path = Path(custom).expanduser()
        if not path.is_absolute():
            raise ValueError("MINIAGENT_HOME 必须是绝对路径")
        return path.resolve()
    return (user_directory() if os.name == "nt" else Path.home() / ".miniagent").resolve()


def checked(path):
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Unsafe MiniAgent storage path: {path}")
    return path


def workspace_root(workspace):
    workspace = Path(workspace).resolve()
    canonical = os.path.normcase(str(workspace))
    name = re.sub(r"[^\w.-]", "_", Path(canonical).name)[:48] or "root"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return checked(home() / "workspaces" / f"{name}-{digest}")


def prepare_workspace(workspace):
    root = workspace_root(workspace)
    for directory in (root.parent.parent, root.parent, root):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def ensure_workspace(workspace):
    root = prepare_workspace(workspace)
    manifest = checked(root / "workspace.json")
    if not manifest.exists():
        write_private(manifest, json.dumps({"version": 1, "path": str(workspace.resolve())}, ensure_ascii=False))
    if read_workspace(root) != workspace.resolve():
        raise ValueError("工作目录与存储记录不匹配")
    return root


def read_workspace(root):
    manifest = checked(root / "workspace.json")
    if not manifest.is_file() or manifest.stat().st_size > 65536:
        raise ValueError("工作目录记录无效")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("path"), str):
        raise ValueError("工作目录记录无效")
    path = Path(data["path"])
    if not path.is_absolute() or workspace_root(path) != root:
        raise ValueError("工作目录记录无效")
    return path


def registered_workspaces():
    for root in sorted((home() / "workspaces").glob("*")):
        try:
            yield root, read_workspace(checked(root))
        except (ValueError, OSError, KeyError, TypeError, RuntimeError):
            continue


def peer_workspaces(current):
    yield current
    for _, path in registered_workspaces():
        if path != current and path.is_dir():
            yield path


def workspaces():
    for root, path in registered_workspaces():
        try:
            count = sum(1 for _ in checked(root / "sessions").glob("*.json"))
            yield {"path": str(path), "count": count, "exists": path.is_dir()}
        except (ValueError, OSError, KeyError, TypeError, RuntimeError):
            continue
