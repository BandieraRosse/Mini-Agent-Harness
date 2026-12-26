"""Detect stale read_file snapshots at compaction using history and disk mtime."""
from __future__ import annotations

import json
from pathlib import Path
import stat

from .budget import ALL_EDIT_TOOLS
from .history_preview import line_source

_VIRTUAL_COMPACT_LOG = ".miniagent/logs/compact.log"


def _json_dict(content) -> dict:
    if not isinstance(content, str):
        return {}
    try:
        value = json.loads(content)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _read_span(result: dict) -> tuple[int, int]:
    start = result.get("offset")
    start = start if type(start) is int and start >= 1 else 1
    next_offset = result.get("next_offset")
    if type(next_offset) is int and next_offset > start:
        return start, next_offset - 1
    content = result.get("content")
    count = len(content.splitlines()) if isinstance(content, str) else 0
    return start, start + max(count - 1, 0)


def _edited_paths(result: dict) -> set[str]:
    if result.get("ok") is not True or result.get("changed") is False:
        return set()
    paths: set[str] = set()
    if isinstance(result.get("path"), str) and result["path"]:
        paths.add(result["path"])
    for item in result.get("files", ()):
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"]:
            paths.add(item["path"])
    return paths


def _disk_mtime_ns(root: Path, rel_path: str, cache: dict[str, int | None]) -> int | None:
    if rel_path in cache:
        return cache[rel_path]
    raw = Path(rel_path)
    if not rel_path or ".." in raw.parts:
        cache[rel_path] = None
        return None
    try:
        target = (root / raw).resolve(strict=False)
        if not target.is_relative_to(root):
            cache[rel_path] = None
            return None
        info = target.stat()
        mtime = info.st_mtime_ns if stat.S_ISREG(info.st_mode) else None
    except (OSError, ValueError, RuntimeError):
        mtime = None
    cache[rel_path] = mtime
    return mtime


def _mark_disk_stale(reads_by_path: dict, stale: set[int], workspace: Path) -> None:
    try:
        root = Path(workspace).resolve()
    except (OSError, RuntimeError, ValueError):
        return
    cache: dict[str, int | None] = {}
    for path, entries in reads_by_path.items():
        if path == _VIRTUAL_COMPACT_LOG:
            continue
        for archive_id, _, _, mtime_ns in entries:
            if archive_id in stale or mtime_ns is None:
                continue
            if _disk_mtime_ns(root, path, cache) != mtime_ns:
                stale.add(archive_id)


def _record_read(archive_id: int, content, reads_by_path: dict, stale: set[int]) -> None:
    result = _json_dict(content)
    path = result.get("path")
    if result.get("ok") is not True or not isinstance(path, str) or not path:
        return
    start, end = _read_span(result)
    mtime_ns = result.get("mtime_ns") if type(result.get("mtime_ns")) is int else None
    for prev_id, prev_start, prev_end, _ in reads_by_path.get(path, ()):
        if start <= prev_start and end >= prev_end:
            stale.add(prev_id)
    reads_by_path.setdefault(path, []).append((archive_id, start, end, mtime_ns))


def stale_read_ids(raw: list[dict], refs: dict[int, object], workspace: Path | None = None) -> set[int]:
    """Identify read_file archive IDs superseded by edits, re-reads, or disk mtime changes."""
    names: dict[str, str] = {}
    reads_by_path: dict[str, list[tuple[int, int, int, int | None]]] = {}
    stale: set[int] = set()
    for i in refs:
        msg = raw[i - 1]
        if msg["role"] != "tool":
            names = {c["id"]: c["function"]["name"] for c in msg.get("tool_calls", ())}
            continue
        name = names.get(msg.get("tool_call_id"))
        if name == "read_file":
            _record_read(i, msg.get("content"), reads_by_path, stale)
        elif name in ALL_EDIT_TOOLS:
            for path in _edited_paths(_json_dict(msg.get("content"))):
                for prev_id, _, _, _ in reads_by_path.get(path, ()):
                    stale.add(prev_id)
    if workspace is not None and reads_by_path:
        _mark_disk_stale(reads_by_path, stale, workspace)
    return stale


def _trim_stale_range(msg: dict, current):
    total = len(line_source(msg)[2].splitlines())
    first = current[0][0] if isinstance(current, list) and current else 1
    return [[first, first]] if total > 1 and 1 <= first <= total else current


def _group_has_prose(raw: list[dict], group: list[int]) -> bool:
    return any(raw[j - 1]["role"] != "tool" and (raw[j - 1].get("content") or "").strip() for j in group)


def deprioritize_stale_batch(raw: list[dict], refs: dict[int, object], group: list[int],
                             stale: set[int]) -> dict[int, object] | None:
    """Drop pure stale read groups from automatic recent retention; trim stale reads in mixed groups."""
    if not stale:
        return {j: refs[j] for j in group}
    tool_ids = [j for j in group if raw[j - 1]["role"] == "tool"]
    if not tool_ids or not any(j in stale for j in tool_ids):
        return {j: refs[j] for j in group}
    if all(j in stale for j in tool_ids) and not _group_has_prose(raw, group):
        return None
    return {j: (_trim_stale_range(raw[j - 1], refs[j]) if j in stale else refs[j]) for j in group}
