"""Bounded workspace traversal and search."""
from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path

from .. import config, storage
from ..tool_errors import ToolError


from .files import _bounded_text, _protected, _source_visible, MAX_OUTPUT_CHARS, _REPARSE_NAME_SURROGATE


MAX_SCAN_FILES = 10_000
MAX_SCAN_ENTRIES = 30_000
IGNORED_DIRS = {".git", ".miniagent", "node_modules", "__pycache__", ".venv", "venv",
                "build", "dist", "target", ".mypy_cache", ".pytest_cache", ".next"}
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".zip",
                   ".gz", ".tar", ".7z", ".exe", ".dll", ".so", ".pyc", ".pyo",
                   ".mp3", ".mp4", ".woff", ".woff2", ".ttf", ".sqlite", ".db",
                   ".bin", ".class", ".o", ".obj", ".a", ".lib", ".dylib", ".bmp"}
# Line boundaries recognized by str.splitlines() besides CR and LF.
_OTHER_LINE_BREAKS = "\v\f\x1c\x1d\x1e\x85\u2028\u2029"


@dataclass
class _ScanState:
    truncated: bool = False
    skipped_directories: int = 0


def _glob_matches(relative: str, pattern: str) -> bool:
    """Match path components without letting ordinary wildcards cross separators."""
    pattern = pattern.replace("\\", "/")
    components = relative.split("/")
    if "/" not in pattern:
        return fnmatch.fnmatchcase(components[-1], pattern)
    # Each state is the number of path components consumed so far. Keeping
    # states explicitly avoids recursive backtracking with repeated '**'.
    states = {0}
    for token in pattern.split("/"):
        if token == ".":
            continue
        if token == "**":
            states = set(range(min(states), len(components) + 1)) if states else set()
        else:
            states = {index + 1 for index in states
                      if index < len(components) and fnmatch.fnmatchcase(components[index], token)}
        if not states:
            return False
    return len(components) in states


def _glob_directory_prefix(pattern: str) -> tuple[str, ...]:
    """Return the leading literal directories of a workspace-relative glob."""
    pattern = pattern.replace("\\", "/")
    if "/" not in pattern:
        return ()
    components = [part for part in pattern.split("/") if part != "."]
    prefix = []
    for part in components[:-1]:
        if not part or any(char in part for char in "*?["):
            break
        prefix.append(part)
    return tuple(prefix)


def _literal_matching_lines(content: str, needle: str):
    """Locate each matching line in a file with only LF or CRLF breaks."""
    start = number = 0
    while (found := content.find(needle, start)) != -1:
        number += content.count("\n", start, found) + 1
        line_start = max(start, content.rfind("\n", start, found) + 1)
        line_end = content.find("\n", found)
        if line_end == -1:
            yield number, content[line_start:]
            return
        yield number, content[line_start:line_end].removesuffix("\r")
        start = line_end + 1


class SearchTools:
    def _safe_entry(self, entry: Path) -> bool:
        return (not entry.is_symlink() and not _protected((entry.name,))
                and entry.name.lower() not in IGNORED_DIRS
                and (entry.is_dir() or entry.suffix.lower() not in BINARY_SUFFIXES))

    def _walk(self, base: Path, scan: _ScanState, directory_prefix: tuple[str, ...] = ()):
        """Discover files in name order within each directory."""
        protected_dir = config.user_directory().resolve()
        private = storage.home() / "workspaces"
        workspace_depth = len(self.workspace.parts) if directory_prefix else 0
        pending = [base]
        scanned = found = 0
        while pending:
            self._check_cancelled()
            folder = pending.pop()
            entries = []
            try:
                with os.scandir(folder) as iterator:
                    for item in iterator:
                        self._check_cancelled()
                        if scanned >= MAX_SCAN_ENTRIES:
                            scan.truncated = True
                            break
                        scanned += 1
                        entries.append(item)
            except OSError:
                if folder == base:
                    raise
                scan.skipped_directories += 1
            directories = []
            for item in sorted(entries, key=lambda entry: entry.name.lower()):
                self._check_cancelled()
                name = item.name
                if name.lower() in IGNORED_DIRS or ":" in name or _protected((name,)):
                    continue
                try:
                    if item.is_symlink():
                        continue
                    entry = Path(item.path)
                    if not _source_visible(entry, protected_dir, item.is_dir(follow_symlinks=False), private):
                        continue
                    # Windows directory enumeration also supplies the reparse tag.
                    # Name surrogates (including junctions) can redirect traversal.
                    if os.name == "nt" and (tag := item.stat(follow_symlinks=False).st_reparse_tag):
                        if tag & _REPARSE_NAME_SURROGATE:
                            continue
                        entry = self._path(str(entry), read_only=True)
                    if item.is_dir(follow_symlinks=False):
                        if directory_prefix:
                            parts = entry.parts[workspace_depth:]
                            depth = min(len(parts), len(directory_prefix))
                            if parts[:depth] != directory_prefix[:depth]:
                                continue
                        directories.append(entry)
                    elif entry.suffix.lower() not in BINARY_SUFFIXES and item.is_file(follow_symlinks=False):
                        found += 1
                        if found > MAX_SCAN_FILES:
                            scan.truncated = True
                            return
                        yield entry
                except OSError:
                    continue
                except ToolError as exc:
                    if exc.code != "PATH_DENIED":
                        raise
            if scan.truncated:
                return
            pending.extend(reversed(directories))

    def _list_directory(self, path: str = ".", offset: int = 0, limit: int = 100) -> dict:
        base = self._path(path, directory=True, read_only=True)
        profile = config.user_directory().resolve()
        private = storage.home() / "workspaces"
        entries = []
        scan_truncated = False
        with os.scandir(base) as iterator:
            for index, item in enumerate(iterator):
                self._check_cancelled()
                if index >= MAX_SCAN_ENTRIES:
                    scan_truncated = True
                    break
                entry = Path(item.path)
                if self._safe_entry(entry) and _source_visible(entry, profile, item.is_dir(follow_symlinks=False), private):
                    entries.append(entry)
        entries.sort(key=lambda p: (not p.is_dir(), p.name.lower()))
        result = []
        chars = 0
        for entry in entries[offset:offset + limit]:
            relative = self._relative(entry)
            if chars + len(relative) > MAX_OUTPUT_CHARS and result:
                break
            result.append({"path": relative, "type": "directory" if entry.is_dir() else "file"})
            chars += len(relative)
        next_offset = offset + len(result)
        return {"ok": True, "entries": result, "next_offset": next_offset,
                "truncated": next_offset < len(entries) or scan_truncated,
                "scan_truncated": scan_truncated}

    def _find_files(self, pattern: str = "*", path: str = ".", offset: int = 0, limit: int = 100) -> dict:
        base = self._path(path, directory=True, read_only=True)
        files = []
        total = chars = 0
        scan = _ScanState()
        more = False
        for entry in self._walk(base, scan):
            relative = self._relative(entry)
            if not _glob_matches(relative, pattern):
                continue
            total += 1
            if total <= offset:
                continue
            if len(files) >= limit or chars + len(relative) > MAX_OUTPUT_CHARS:
                more = True
                break
            files.append(relative)
            chars += len(relative)
        return {"ok": True, "files": files, "next_offset": offset + len(files),
                "truncated": more or scan.truncated, "scan_truncated": scan.truncated,
                "skipped_directories": scan.skipped_directories}

    def _search_text(self, query: str | None = None, path: str = ".", case_sensitive: bool = True,
                     offset: int = 0, limit: int = 100, include_glob: str = "*",
                     exclude_glob: str = "", context_lines: int = 0, files_only: bool = False,
                     queries: list[str] | None = None) -> dict:
        if (query is None) == (queries is None):
            raise ToolError("Provide exactly one of query or queries.")
        if queries is not None and (not 1 <= len(queries) <= 16
                                    or any(not isinstance(term, str) or len(term) > 4096 for term in queries)):
            raise ToolError("queries must contain 1..16 strings of at most 4096 characters each.")
        terms = queries if queries is not None else [query]
        if any(not term or "\n" in term or "\r" in term for term in terms):
            raise ToolError("Search terms must be nonempty literal text on one line.")
        base = self._path(path, read_only=True)
        if not base.exists():
            raise ToolError("Search path does not exist.", "NOT_FOUND")
        needles = set(terms if case_sensitive else (term.casefold() for term in terms))
        literal = next(iter(needles)) if case_sensitive and len(needles) == 1 and not context_lines else None
        filter_paths = include_glob != "*" or bool(exclude_glob)
        directory_prefix = _glob_directory_prefix(include_glob)
        matches = []
        count = chars = skipped = 0
        scan = _ScanState()
        more = False
        for entry in self._walk(base, scan, directory_prefix) if base.is_dir() else [base]:
            self._check_cancelled()
            relative = None
            if filter_paths:
                relative = self._relative(entry)
                if not _glob_matches(relative, include_glob) or (exclude_glob and _glob_matches(relative, exclude_glob)):
                    continue
            try:
                _, content = self._read(entry)
            except (OSError, ToolError):
                skipped += 1
                continue
            self._check_cancelled()
            searchable = content if case_sensitive else content.casefold()
            if not any(needle in searchable for needle in needles):
                continue
            lines = []
            if (literal is not None and not any(char in content for char in _OTHER_LINE_BREAKS)
                    and ("\r" not in content or content.count("\r") == content.count("\r\n"))):
                matching_lines = _literal_matching_lines(content, literal)
            else:
                lines = content.splitlines()
                matching_lines = self._matching_lines(lines, needles, case_sensitive)
            excerpts = {}

            def excerpt_for(index, line):
                if index not in excerpts:
                    text = self.redact(line)
                    excerpts[index] = {"line": index + 1, "text": _bounded_text(text, 1000),
                                       "line_truncated": len(text) > 1000}
                return excerpts[index]

            for number, line in matching_lines:
                self._check_cancelled()
                count += 1
                if count <= offset:
                    if files_only:
                        break
                    continue
                if len(matches) >= limit:
                    more = True
                    break
                if relative is None:
                    relative = self._relative(entry)
                item, item_chars = relative, len(relative)
                if not files_only:
                    item = {"path": relative, **excerpt_for(number - 1, line)}
                    item_chars += len(item["text"])
                    if context_lines:
                        context = [excerpt_for(index, lines[index])
                                   for index in range(max(0, number - 1 - context_lines), min(len(lines), number + context_lines))
                                   if index != number - 1]
                        item["context"] = context
                        item_chars += sum(len(row["text"]) for row in context)
                if chars + item_chars > MAX_OUTPUT_CHARS:
                    more = True
                    break
                matches.append(item)
                chars += item_chars
                if files_only:
                    break
            if more:
                break
        return {"ok": True, "files" if files_only else "matches": matches, "next_offset": offset + len(matches),
                "truncated": more or scan.truncated, "scan_truncated": scan.truncated,
                "skipped_files": skipped, "skipped_directories": scan.skipped_directories}

    def _matching_lines(self, lines: list[str], needles: set[str], case_sensitive: bool):
        for number, line in enumerate(lines, 1):
            self._check_cancelled()
            haystack = line if case_sensitive else line.casefold()
            if any(needle in haystack for needle in needles):
                yield number, line
