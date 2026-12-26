"""Workspace paths, UTF-8 reads and transactional file edits."""
from __future__ import annotations

import difflib
import errno
import os
from pathlib import Path
import stat
import tempfile

from ..locks import acquire_lock
from .. import config
from ..storage import workspace_root
from ..sessions import COMPACT_LOG, safe_compact_log
from ..tool_errors import ToolError, tool_failure


from .edits import apply_edits, validate_edits
from .symbols import PYTHON_SUFFIXES, is_supported_path, list_c_symbols, list_python_symbols


MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 24_000
READ_FILE_MAX_OUTPUT_CHARS = 48_000
READ_FILE_DEFAULT_LIMIT = 600
READ_FILE_MAX_LIMIT = 2000
_REPARSE_NAME_SURROGATE = 0x20000000


def _protected(parts: tuple[str, ...]) -> bool:
    return any(part.lower() in {".git", ".deepseek_api_key", ".openai_api_key", ".api_key", ".env", "chatgpt-auth.dat", "chatgpt-auth.lock"}
               or part.lower().endswith(".key")
               or part.lower().startswith("chatgpt-auth-")
               or (part.lower().startswith(".env.") and not part.lower().endswith(".example"))
               for part in parts)


def _credential_directory() -> Path:
    return config.user_directory().resolve() / "keys"


def _check_credentials(candidate: Path, resolved: Path):
    keys = _credential_directory()
    if candidate.is_relative_to(keys) or resolved.is_relative_to(keys):
        raise ToolError("MiniAgent API credentials are protected.", "PATH_DENIED")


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


class FileTools:
    def change_summary(self):
        def read_current(path):
            return self._read(self._creation_path(path))[0]
        return self.changes.summary(read_current)

    def _path(self, value: str, *, directory: bool = False, read_only: bool = False) -> Path:
        if not value or "\x00" in value:
            raise ToolError("Path must be nonempty and contain no NUL characters.")
        raw = Path(value)
        if ".." in raw.parts:
            raise ToolError("Parent traversal ('..') is not allowed.", "PATH_DENIED")
        candidate = raw if raw.is_absolute() else self.workspace / raw
        if candidate == self.workspace / ".miniagent" / COMPACT_LOG and not candidate.exists():
            return self._virtual_compact_log(read_only)
        try:
            lexical = candidate.relative_to(self.workspace)
            resolved = candidate.resolve(strict=False)
            relative = resolved.relative_to(self.workspace)
        except (ValueError, RuntimeError) as exc:
            raise ToolError("Path is outside the workspace or traverses an invalid symlink.", "PATH_DENIED") from exc
        if _protected(lexical.parts) or _protected(relative.parts):
            raise ToolError("Credentials and Git metadata are protected.", "PATH_DENIED")
        _check_credentials(candidate, resolved)
        # Windows NTFS alternate streams must not bypass the filename checks.
        if any(":" in part for part in lexical.parts):
            raise ToolError("Alternate data streams are not supported.", "PATH_DENIED")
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
            if _protected(path.parts) or any(":" in part for part in path.parts[1:]):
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

    def _read_file(self, path: str, offset: int = 1, limit: int = READ_FILE_DEFAULT_LIMIT, column: int = 0) -> dict:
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
        output = []
        used = consumed = 0
        next_column = column
        while index < len(lines) and consumed < limit:
            line = lines[index].rstrip("\r\n")
            prefix = f"{index + 1}: "
            available = READ_FILE_MAX_OUTPUT_CHARS - used - len(prefix) - 1
            if available <= 0:
                break
            fragment = line[next_column:next_column + available]
            output.append(prefix + fragment)
            used += len(prefix) + len(fragment) + 1
            if next_column + len(fragment) < len(line):
                next_column += len(fragment)
                break
            index += 1
            consumed += 1
            next_column = 0
        return {"ok": True, "path": self._relative(target),
                "content": "\n".join(output), "total_lines": len(lines), "offset": offset,
                "next_offset": index + 1, "next_column": next_column, "truncated": index < len(lines),
                "mtime_ns": mtime_ns}

    def _list_symbols(self, path: str, offset: int = 0, limit: int = 100) -> dict:
        target = self._path(path, read_only=True)
        if not is_supported_path(target):
            raise ToolError("Symbol listing supports Python (.py/.pyi) and C/C++/header/GLSL files. Use search_text or read_file for this file.")
        _, source = self._read(target)
        rel = self._relative(target)
        if target.suffix.lower() in PYTHON_SUFFIXES:
            try:
                symbols, truncated = list_python_symbols(source, rel, offset, limit, MAX_OUTPUT_CHARS, self._check_cancelled)
            except SyntaxError as exc:
                raise ToolError(f"Cannot parse Python at line {exc.lineno}: {exc.msg}. Inspect the source with read_file.") from exc
            except RecursionError as exc:
                raise ToolError("Python source is too deeply nested to list symbols. Use read_file.") from exc
        else:
            symbols, truncated = list_c_symbols(source, offset, limit, MAX_OUTPUT_CHARS, self._check_cancelled)
        result = {"ok": True, "path": rel, "symbols": symbols, "truncated": truncated}
        if truncated:
            result["next_offset"] = offset + len(symbols)
        return result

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
                os.replace(temporary, target)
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

    def _edit_file(self, path: str, edits: list) -> dict:
        target = self._path(path)
        parsed = validate_edits(edits, MAX_FILE_BYTES)
        original, before = self._read(target)
        rel = self._relative(target)
        after, failure = apply_edits(before, rel, parsed, self.redact)
        if failure is not None:
            return failure
        updated = after.encode("utf-8")
        self.changes.prepare(rel, original, updated)
        result = self._commit([(target, original, updated)], path=rel)
        if result.get("ok") and result.get("changed"):
            result["edits_applied"] = len(parsed)
        return result

    def _stage_edit(self, target, original, updated):
        if self._path(str(target)) != target or self._read(target)[0] != original:
            raise ToolError(f"File changed since edit preparation: {self._relative(target)}", "EDIT_CONFLICT")
        return self._stage(target, updated, stat.S_IMODE(target.stat().st_mode))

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
        diff = "\n".join(self._diff(path, _text(before), _text(after)) for path, before, after in changes)
        if not self._approve_file(diff):
            return tool_failure("APPROVAL_DENIED", "User declined file changes.", declined=True, files_modified=False)
        staged: list[tuple[Path, Path]] = []
        applied = []
        try:
            with self._write_lock():
                for target, original, updated in changes:
                    staged.append((target, self._stage_edit(target, original, updated)))
                for target, temporary in staged:
                    os.replace(temporary, target)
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
