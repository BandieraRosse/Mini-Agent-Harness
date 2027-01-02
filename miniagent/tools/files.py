"""Workspace paths, UTF-8 reads and transactional file edits."""
from __future__ import annotations

import difflib
import errno
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from ..budget import estimate_tokens, token_units
from ..locks import acquire_lock
from ..security import protected_path as _protected
from .. import config
from ..storage import workspace_root
from ..sessions import COMPACT_LOG, safe_compact_log
from ..tool_errors import ToolError, tool_failure


from .edits import apply_edits, remember_preflight, validate_edits


MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 24_000
READ_FILE_DEFAULT_LIMIT = 48
READ_FILE_MAX_LIMIT = 2000
READ_FILE_DEFAULT_MAX_TOKENS = 1_200
READ_FILE_EXPLICIT_MAX_TOKENS = 4_000
READ_FILE_MAX_OUTPUT_CHARS = READ_FILE_DEFAULT_MAX_TOKENS * 3
_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")
_MD_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_MAX_REMAINING_HEADINGS = 20
_REPARSE_NAME_SURROGATE = 0x20000000


def _credential_directory() -> Path:
    return config.user_directory().resolve() / "keys"


def _credential_directories() -> tuple[Path, ...]:
    home = Path.home().resolve()
    return (_credential_directory(), home / ".ssh", home / ".aws", home / ".gnupg")


def _in_credential_directory(path: Path, dirs: tuple[Path, ...] | None = None) -> bool:
    for protected in dirs if dirs is not None else _credential_directories():
        if path.is_relative_to(protected):
            return True
    return False


def _has_ads(path: Path) -> bool:
    parts = path.parts[1:] if path.anchor else path.parts
    return any(":" in part for part in parts)


def _check_credentials(candidate: Path, resolved: Path):
    dirs = _credential_directories()
    if _in_credential_directory(candidate, dirs) or _in_credential_directory(resolved, dirs):
        raise ToolError("Credentials directory is protected.", "PATH_DENIED")


def _text(data: bytes) -> str:
    if b"\x00" in data:
        raise ToolError("Binary files are not supported by text tools.", "UNSUPPORTED_FILE")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError("File is not UTF-8 text; use a shell command for other encodings.", "UNSUPPORTED_FILE") from exc


def _bounded_text(value: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "\n[truncated]"


def _dense_cost(text: str) -> int:
    # A second, conservative estimate for packed data, numbered rows and mixed IDs.
    # Discount only common ASCII runs; alternating letters/digits can cost one token each.
    return len(re.sub(r"[a-z]{2}|[0-9]{2}| {2,8}", "x", text).encode("utf-8"))


def _fit_line_fragment(text: str, max_chars: int, max_units: int, measure=token_units) -> str:
    if max_chars <= 0 or max_units <= 0 or not text:
        return ""
    candidate = text[:max_chars]
    if measure(candidate) <= max_units:
        return candidate
    lo, hi = 0, len(candidate)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure(candidate[:mid]) <= max_units:
            lo = mid
        else:
            hi = mid - 1
    return candidate[:lo]


def _remaining_markdown_headings(lines: list[str], start_index: int, budget: int) -> list[str]:
    in_fence = False
    for prior in lines[:start_index]:
        if _MD_FENCE_RE.match(prior):
            in_fence = not in_fence
    headings = []
    for lineno, raw in enumerate(lines[start_index:], start_index + 1):
        line = raw.rstrip("\r\n")
        if _MD_FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _MD_HEADING_RE.match(line)
        if not match:
            continue
        title = match.group(2).strip()
        if len(title) > 80:
            title = title[:77] + "..."
        heading = f"{lineno}: {match.group(1)} {title}"
        budget -= _dense_cost(json.dumps([heading], ensure_ascii=False))
        if budget < 0:
            break
        headings.append(heading)
        if len(headings) >= _MAX_REMAINING_HEADINGS:
            break
    return headings


class FileTools:
    def change_summary(self):
        def read_current(path):
            return self._read(self._creation_path(path))[0]
        return self.changes.summary(read_current)

    def _validate_target(self, candidate: Path, resolved: Path, *, read_only: bool) -> None:
        if not read_only and candidate.is_symlink():
            raise ToolError("Refusing to write through a symlink.", "PATH_DENIED")
        if _protected(candidate.parts) or _protected(resolved.parts):
            raise ToolError("Credentials and Git metadata are protected.", "PATH_DENIED")
        _check_credentials(candidate, resolved)
        if _has_ads(candidate) or _has_ads(resolved):
            raise ToolError("Alternate data streams are not supported.", "PATH_DENIED")
        if not read_only and resolved in (
            self.workspace / ".miniagent" / COMPACT_LOG,
            workspace_root(self.workspace) / COMPACT_LOG,
        ):
            raise ToolError("The compact log is read-only.", "PATH_DENIED")

    def _path(self, value: str, *, directory: bool = False, read_only: bool = False) -> Path:
        if not value or "\x00" in value:
            raise ToolError("Path must be nonempty and contain no NUL characters.")
        raw = Path(value).expanduser()
        if not raw.drive and any(":" in part for part in raw.parts):
            raise ToolError("Alternate data streams are not supported.", "PATH_DENIED")
        candidate = raw if raw.is_absolute() else self.workspace / raw
        if candidate == self.workspace / ".miniagent" / COMPACT_LOG and not candidate.exists():
            return self._virtual_compact_log(read_only)
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ToolError("Invalid path or symlink.", "PATH_DENIED") from exc
        self._validate_target(candidate, resolved, read_only=read_only)
        if directory and not resolved.is_dir():
            raise ToolError("Directory does not exist.", "NOT_FOUND")
        return resolved

    def _virtual_compact_log(self, read_only: bool) -> Path:
        if not read_only:
            raise ToolError("The virtual compact log is read-only.", "PATH_DENIED")
        log = workspace_root(self.workspace) / COMPACT_LOG
        if not safe_compact_log(self.workspace, log):
            raise ToolError("Unsafe compact log path.", "PATH_DENIED")
        _check_credentials(log, log)
        return log

    def _relative(self, path: Path) -> str:
        if not path.is_relative_to(self.workspace) and path == workspace_root(self.workspace) / COMPACT_LOG:
            return ".miniagent/logs/compact.log"
        return path.relative_to(self.workspace).as_posix() if path.is_relative_to(self.workspace) else str(path)

    def _creation_path(self, value: str) -> Path:
        if not value or "\x00" in value:
            raise ToolError("Invalid file name.")
        try:
            raw = Path(value).expanduser()
            candidate = self.workspace / raw
            # Resolve existing parents strictly, allowing only missing directories.
            parent = candidate.parent
            missing = []
            while not parent.exists() and not parent.is_symlink() and parent != parent.parent:
                missing.append(parent.name)
                parent = parent.parent
            target = parent.resolve(strict=True).joinpath(*reversed(missing), candidate.name).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ToolError("Cannot resolve creation path or invalid symlink.", "PATH_DENIED") from exc
        if candidate.is_symlink():
            raise ToolError("Refusing to write through a symlink.", "PATH_DENIED")
        for path in (candidate, target):
            if _protected(path.parts) or _has_ads(path):
                raise ToolError("Protected file or alternate data stream.", "PATH_DENIED")
        _check_credentials(candidate, target)
        if target in (self.workspace / ".miniagent" / COMPACT_LOG, workspace_root(self.workspace) / COMPACT_LOG):
            raise ToolError("The compact log is read-only.", "PATH_DENIED")
        return target

    def _read_with_stat(self, path: Path) -> tuple[bytes, str, int]:
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise ToolError("File does not exist or is not a regular file.", "NOT_FOUND") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ToolError("File does not exist or is not a regular file.", "NOT_FOUND")
        if info.st_size > MAX_FILE_BYTES:
            raise ToolError(f"File exceeds {MAX_FILE_BYTES} bytes; use a bounded shell read.", "UNSUPPORTED_FILE")
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ToolError(f"File exceeds {MAX_FILE_BYTES} bytes; use a bounded shell read.", "UNSUPPORTED_FILE")
        return data, _text(data), info.st_mtime_ns

    def _read(self, path: Path) -> tuple[bytes, str]:
        data, text, _ = self._read_with_stat(path)
        return data, text

    def _read_file(self, path: str, offset: int = 1, limit: int | None = None, column: int = 0,
                   max_tokens: int = READ_FILE_DEFAULT_MAX_TOKENS) -> dict:
        target = self._path(path, read_only=True)
        _, content, mtime_ns = self._read_with_stat(target)
        # Redact before paging so a key split across two pages cannot be reconstructed.
        content = self.redact(content)
        lines = content.splitlines(keepends=True)
        if offset > len(lines) + 1:
            raise ToolError(f"offset exceeds the end of file ({len(lines)} lines).")
        index = offset - 1
        if column and (index >= len(lines) or column >= len(lines[index].rstrip("\r\n"))):
            raise ToolError("column exceeds the selected line.")
        # Reserve the projected JSON header (including the escaped path) even on a full-size read.
        relative = self._relative(target)
        available = READ_FILE_EXPLICIT_MAX_TOKENS - 160 - _dense_cost(json.dumps(relative, ensure_ascii=False))
        if available < 16:
            raise ToolError("Path too long for a bounded read.")
        body, index, next_column, reason = self._read_page(
            lines, index, limit or READ_FILE_DEFAULT_LIMIT, column, min(max_tokens, available), available)
        truncated = index < len(lines)
        result = {"ok": True, "path": relative,
                  "content": body, "total_lines": len(lines), "offset": offset,
                  "next_offset": index + 1, "next_column": next_column, "truncated": truncated,
                  "mtime_ns": mtime_ns}
        if truncated:
            result['cut_reason'] = reason or ('requested_lines' if limit else 'default_lines')
        if truncated and next_column == 0 and target.suffix.lower() in {".md", ".markdown"}:
            remaining = available - max(estimate_tokens(body), _dense_cost(body))
            headings = _remaining_markdown_headings(lines, index, min(200, remaining))
            if headings:
                result["remaining_headings"] = headings
        return result

    def _read_page(self, lines, index, max_lines, column, max_tokens, available):
        output, end, next_column, reason = self._slice_lines(
            lines, index, max_lines, column, max_tokens * 3, max_tokens * 6)
        body = "\n".join(output)
        if len(body.encode("utf-8")) <= available or _dense_cost(body) <= available:
            return body, end, next_column, reason
        # Re-slice, rather than trim the returned text and leave a gap at the next offset.
        cap = len(_fit_line_fragment(body, len(body), available, _dense_cost))
        output, end, next_column, _ = self._slice_lines(lines, index, max_lines, column, cap, max_tokens * 6)
        return "\n".join(output), end, next_column, "tokens"

    @staticmethod
    def _slice_lines(lines: list[str], index: int, max_lines: int, column: int,
                     char_cap: int, unit_cap: int) -> tuple[list[str], int, int, str | None]:
        output = []
        reason = None
        used_chars = used_units = consumed = 0
        next_column = column
        while index < len(lines) and consumed < max_lines:
            line = lines[index].rstrip("\r\n")
            prefix = f"{index + 1}: "
            avail_chars = char_cap - used_chars - len(prefix) - 1
            avail_units = unit_cap - used_units - token_units(prefix) - 2
            if avail_chars <= 0 or avail_units <= 0:
                reason = 'chars' if avail_chars <= 0 else 'tokens'
                break
            rest = line[next_column:]
            fragment = _fit_line_fragment(rest, avail_chars, avail_units)
            if len(fragment) < len(rest):
                reason = 'chars' if len(fragment) == avail_chars else 'tokens'
                if output and next_column == 0:
                    break
                if not fragment and rest:
                    fragment = rest[0]
                output.append(prefix + fragment)
                next_column += len(fragment)
                break
            output.append(prefix + fragment)
            used_chars += len(prefix) + len(fragment) + 1
            used_units += token_units(prefix) + token_units(fragment) + 2
            index += 1
            consumed += 1
            next_column = 0
        return output, index, next_column, reason

    def _diff(self, path: Path, before: str, after: str, *, created: bool = False) -> str:
        name = self._relative(path)
        fromfile = "/dev/null" if created else "a/" + name
        parts = difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                     fromfile=fromfile, tofile="b/" + name)
        return self.redact("".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                                  for line in parts))

    def _stage(self, target: Path, data: bytes, mode: int | None) -> Path:
        descriptor, name = tempfile.mkstemp(prefix=".miniagent-edit-", dir=target.parent)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                temporary.chmod(mode)
            return temporary
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _write_file(self, path: str, content: str) -> dict:
        target = self._creation_path(path)
        data = content.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ToolError("File exceeds the file size limit.")
        _text(data)
        rel = self._relative(target)
        if target.exists():
            return self._overwrite_file(path, target, rel, content, data)
        self.changes.prepare(rel, None, data)
        diff = self._diff(target, "", content, created=True)
        label = "Write" if target.is_relative_to(self.workspace) else "Write outside workspace"
        if not self._approve_file(f"{label} {rel}\n{diff}"):
            return tool_failure("APPROVAL_DENIED", "User declined file write.", declined=True, files_modified=False)
        with self._write_lock():
            if self._creation_path(path) != target or target.exists():
                raise ToolError("Path changed while awaiting approval; retry after reading the workspace.", "EDIT_CONFLICT")
            target.parent.mkdir(parents=True, exist_ok=True)
            self._publish_new_file(target, data)
            self.changes.applied(rel)
        return {"ok": True, "path": rel, "changed": True, "created": True,
                "diff": _bounded_text(diff), "diff_truncated": len(diff) > MAX_OUTPUT_CHARS}

    def _overwrite_file(self, path: str, target: Path, rel: str, content: str, data: bytes) -> dict:
        original, before = self._read(target)
        mode = stat.S_IMODE(target.stat().st_mode)
        self.changes.prepare(rel, original, data)
        if original == data:
            return {"ok": True, "path": rel, "changed": False, "created": False, "diff": ""}
        diff = self._diff(target, before, content)
        label = "Write" if target.is_relative_to(self.workspace) else "Write outside workspace"
        if not self._approve_file(f"{label} {rel}\n{diff}"):
            return tool_failure("APPROVAL_DENIED", "User declined file write.", declined=True, files_modified=False)
        temporary: Path | None = None
        try:
            with self._write_lock():
                if self._creation_path(path) != target or not target.exists() or self._read(target)[0] != original:
                    raise ToolError(f"File changed since write preparation: {rel}", "EDIT_CONFLICT")
                temporary = self._stage(target, data, mode)
                self._replace_existing(temporary, target, original, data)
                temporary = None
                self.changes.applied(rel)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return {"ok": True, "path": rel, "changed": True, "created": False,
                "diff": _bounded_text(diff), "diff_truncated": len(diff) > MAX_OUTPUT_CHARS}

    def _write_lock(self):
        return acquire_lock(self.workspace, "workspace.lock", check_cancelled=self._check_cancelled)

    def _publish_new_file(self, target: Path, data: bytes) -> None:
        temporary = self._stage(target, data, None)
        try:
            # Hard linking publishes the complete file atomically and fails if it exists.
            link = getattr(os, "link", None)
            if link is not None:
                try:
                    link(temporary, target)
                except NotImplementedError:
                    link = None
                except OSError as exc:
                    if exc.errno not in {errno.ENOSYS, errno.ENOTSUP, errno.EPERM, errno.EXDEV}:
                        raise
                    link = None
            if link is None:
                # Some Android Python builds lack link(); exclusive creation still
                # prevents overwrites, but readers may observe incomplete content.
                with target.open("xb") as handle:
                    try:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    except BaseException:
                        identity = os.fstat(handle.fileno())
                        handle.close()
                        if target.exists() and os.path.samestat(identity, target.stat()):
                            target.unlink()
                        raise
        finally:
            temporary.unlink(missing_ok=True)

    def _edit_scope(self):
        data = getattr(self.session, 'data', None) or {}
        return data.get('id'), (data.get('active_turn') or {}).get('start')

    def _edit_file(self, path: str, edits: list, reuse: str | None = None) -> dict:
        pending = self._pending_edits.pop(reuse, None)
        target = self._path(path)
        scope = self._edit_scope()
        self._pending_edits = {k: p for k, p in self._pending_edits.items()
                               if p.scope == scope and (reuse is not None or p.target != target)}
        if reuse is not None and (not pending or pending.scope != scope or pending.target != target):
            return tool_failure('EDIT_CONFLICT', 'No matching preflight for this file and turn.',
                                reason='preflight_expired')
        parsed = validate_edits(edits, MAX_FILE_BYTES)
        original, before = self._read(target)
        if pending:
            parsed = validate_edits(pending.correct(original, edits), MAX_FILE_BYTES)
        rel = self._relative(target)
        after, failure = apply_edits(before, rel, parsed, self.redact)
        if failure is not None:
            if reuse is None:
                remember_preflight(self._pending_edits, scope, target, original, edits, failure)
            return failure
        updated = after.encode("utf-8")
        self.changes.prepare(rel, original, updated)
        result = self._commit([(target, original, updated)], path=rel)
        if result.get("ok") and result.get("changed"):
            result["edits_applied"] = len(parsed)
        return result

    def _replace_existing(self, temporary, target, original, updated):
        for delay in (0.03, 0.08, 0.15, None):
            try:
                os.replace(temporary, target)
                return
            except OSError as exc:
                if delay is None or getattr(exc, 'winerror', None) not in (5, 32, 33):
                    raise
            time.sleep(delay)
            self._check_cancelled()
            self._check_original(target, original)
            if temporary.is_symlink() or temporary.read_bytes() != updated:
                raise ToolError('Staged content changed before replacement.', 'EDIT_CONFLICT')

    def _check_original(self, target, original):
        if self._path(str(target)) != target or self._read(target)[0] != original:
            raise ToolError(f"File changed since edit preparation: {self._relative(target)}", "EDIT_CONFLICT")

    def _stage_edit(self, target, original, updated):
        self._check_original(target, original)
        return self._stage(target, updated, stat.S_IMODE(target.stat().st_mode))

    def _edit_approval_detail(self, changes: list[tuple[Path, bytes, bytes]], diff: str) -> str:
        outside = [self._relative(item) for item, _, _ in changes if not item.is_relative_to(self.workspace)]
        return f"Edit outside workspace {', '.join(outside)}\n{diff}" if outside else diff

    def _commit(self, changes: list[tuple[Path, bytes, bytes]], *, path: str | None = None) -> dict:
        for _, _, data in changes:
            if len(data) > MAX_FILE_BYTES:
                raise ToolError("Result exceeds the file size limit.")
            _text(data)
        changes = [change for change in changes if change[1] != change[2]]
        if not changes:
            res = {"ok": True, "changed": False, "files": [], "diff": ""}
            if path is not None:
                res["path"] = path
            return res
        diff = "\n".join(self._diff(item, _text(before), _text(after)) for item, before, after in changes)
        if not self._approve_file(self._edit_approval_detail(changes, diff)):
            return tool_failure("APPROVAL_DENIED", "User declined file changes.", declined=True, files_modified=False)
        staged: list[tuple[Path, Path]] = []
        applied = []
        try:
            with self._write_lock():
                for target, original, updated in changes:
                    staged.append((target, self._stage_edit(target, original, updated)))
                for (target, temporary), (_, original, updated) in zip(staged, changes):
                    self._replace_existing(temporary, target, original, updated)
                    applied.append(self._relative(target))
                    self.changes.applied(applied[-1])
        except OSError as exc:
            # Multi-file filesystem transactions do not exist here; explicitly report partial writes.
            return tool_failure("PARTIAL_WRITE" if applied else "IO_ERROR", str(exc), applied_files=applied,
                                partial_write=bool(applied), guidance="Read affected files before retrying; existing changes were not rolled back.")
        finally:
            for _, temporary in staged:
                temporary.unlink(missing_ok=True)
        res = {"ok": True, "changed": True,
               "files": [{"path": self._relative(item)} for item, _, _ in changes],
               "diff": _bounded_text(diff), "diff_truncated": len(diff) > MAX_OUTPUT_CHARS}
        if path is not None:
            res["path"] = path
        return res
