"""Bounded workspace traversal and search."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
import fnmatch
import os
from pathlib import Path

from ..tool_errors import ToolError


from .files import (
    _protected, _credential_directories, _in_credential_directory,
    MAX_OUTPUT_CHARS, _REPARSE_NAME_SURROGATE,
)
from .rg_search import (
    GitIgnore, RgContext, SEARCH_DEFAULT_LIMIT, SEARCH_MAX_OUTPUT_CHARS,
    SEARCH_DEFAULT_TOKENS, SEARCH_MAX_OUTPUT_TOKENS, detect_rg, rg_find_files, rg_search_text,
    search_excerpt, search_item_cost, summarize_top_files,
)


MAX_SCAN_FILES = 10_000
MAX_SCAN_ENTRIES = 30_000
IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
                "build", "dist", "target", ".mypy_cache", ".pytest_cache", ".next", ".worktrees"}
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".zip",
                   ".gz", ".tar", ".7z", ".exe", ".dll", ".so", ".pyc", ".pyo",
                   ".mp3", ".mp4", ".woff", ".woff2", ".ttf", ".sqlite", ".db",
                   ".bin", ".class", ".o", ".obj", ".a", ".lib", ".dylib", ".bmp",
                   ".ttex", ".rmesh", ".glb", ".tsnd", ".tmesh", ".ssfs", ".rgb",
                   ".wav", ".ogg", ".flac", ".spv", ".pdb", ".fbx", ".blend",
                   ".dds", ".ktx", ".ktx2", ".wasm", ".ilk", ".exp"}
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
            yield number, content[line_start:], found - line_start
            return
        yield number, content[line_start:line_end].removesuffix("\r"), found - line_start
        start = line_end + 1


def _search_terms(query, queries):
    if (query is None) == (queries is None):
        raise ToolError("Provide exactly one of query or queries.")
    if queries is not None and (not 1 <= len(queries) <= 16
                                or any(not isinstance(term, str) or len(term) > 4096 for term in queries)):
        raise ToolError("queries must contain 1..16 strings of at most 4096 characters each.")
    terms = queries if queries is not None else [query]
    if any(not term or "\n" in term or "\r" in term for term in terms):
        raise ToolError("Search terms must be nonempty text on one line.")
    return terms


@dataclass(frozen=True)
class _SearchOptions:
    path: str = "."
    case_sensitive: bool = True
    offset: int = 0
    limit: int = SEARCH_DEFAULT_LIMIT
    include_glob: str = "*"
    exclude_glob: str = ""
    context_lines: int = 0
    files_only: bool = False

    @property
    def max_units(self):
        return 6 * (SEARCH_MAX_OUTPUT_TOKENS if self.files_only else SEARCH_DEFAULT_TOKENS)


@dataclass
class _SearchPage:
    options: _SearchOptions
    matches: list = field(default_factory=list)
    count: int = 0
    chars: int = 0
    units: int = 0
    skipped: int = 0

    def regex_hits(self, worker, content):
        # Skip inside the child so even a large offset keeps the reply bounded.
        files_only = self.options.files_only
        skip = 0 if files_only else max(0, self.options.offset - self.count)
        cap = 1 if files_only else self.options.limit - len(self.matches) + 1
        skipped, hits = worker.request(content, skip, cap, file=True)
        self.count += skipped
        lines = content.splitlines() if hits else []
        return lines, ((n, lines[n - 1], column) for n, column in hits)


class SearchTools:
    def _rg_context(self) -> RgContext | None:
        rg = detect_rg()
        if rg is None:
            return None
        return RgContext(
            rg=rg, workspace=self.workspace, ignored_dirs=IGNORED_DIRS,
            binary_suffixes=BINARY_SUFFIXES, glob_matches=_glob_matches,
            redact=self.redact, check=self._check_cancelled,
        )

    def _gitignored(self, ignore: GitIgnore, entry: Path, *, is_dir: bool) -> bool:
        try:
            rel = entry.relative_to(ignore.workspace).as_posix()
        except ValueError:
            return False
        return ignore.is_ignored(rel, is_dir=is_dir)

    def _search_root(self, base: Path) -> Path:
        if base.is_relative_to(self.workspace):
            return self.workspace
        return base if base.is_dir() else base.parent

    def _match_path(self, base: Path, entry: Path) -> str:
        root = self._search_root(base)
        return entry.relative_to(root).as_posix() if entry.is_relative_to(root) else entry.name

    def _accept_dir(self, ignore: GitIgnore, entry: Path, directory_prefix: tuple[str, ...], workspace_depth: int) -> bool:
        if self._gitignored(ignore, entry, is_dir=True):
            return False
        if directory_prefix:
            parts = entry.parts[workspace_depth:]
            depth = min(len(parts), len(directory_prefix))
            if parts[:depth] != directory_prefix[:depth]:
                return False
        return True

    def _safe_entry(self, entry: Path) -> bool:
        return (not entry.is_symlink() and not _protected((entry.name,))
                and entry.name.lower() not in IGNORED_DIRS
                and (entry.is_dir() or entry.suffix.lower() not in BINARY_SUFFIXES))

    def _walk(self, base: Path, scan: _ScanState, directory_prefix: tuple[str, ...], check, excluded=BINARY_SUFFIXES):
        """Discover files in name order within each directory."""
        cred_dirs = _credential_directories()
        root = self._search_root(base)
        ignore = GitIgnore(root)
        workspace_depth = len(root.parts) if directory_prefix else 0
        pending = [base]
        scanned = found = 0
        while pending:
            check()
            folder = pending.pop()
            ignore.load_dir(folder)
            entries = []
            try:
                with os.scandir(folder) as iterator:
                    for item in iterator:
                        check()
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
                check()
                name = item.name
                if name.lower() in IGNORED_DIRS or ":" in name or _protected((name,)):
                    continue
                try:
                    if item.is_symlink():
                        continue
                    entry = Path(item.path)
                    if _in_credential_directory(entry, cred_dirs):
                        continue
                    # Windows directory enumeration also supplies the reparse tag.
                    # Name surrogates (including junctions) can redirect traversal.
                    if os.name == "nt" and (tag := item.stat(follow_symlinks=False).st_reparse_tag):
                        if tag & _REPARSE_NAME_SURROGATE:
                            continue
                        entry = self._path(str(entry), read_only=True)
                    if item.is_dir(follow_symlinks=False):
                        if self._accept_dir(ignore, entry, directory_prefix, workspace_depth):
                            directories.append(entry)
                    elif (entry.suffix.lower() not in excluded and item.is_file(follow_symlinks=False)
                          and not self._gitignored(ignore, entry, is_dir=False)):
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
        cred_dirs = _credential_directories()
        entries = []
        scan_truncated = False
        with os.scandir(base) as iterator:
            for index, item in enumerate(iterator):
                self._check_cancelled()
                if index >= MAX_SCAN_ENTRIES:
                    scan_truncated = True
                    break
                entry = Path(item.path)
                if self._safe_entry(entry) and not _in_credential_directory(entry, cred_dirs):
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
        if (ctx := self._rg_context()) is not None:
            return rg_find_files(ctx, base, pattern, offset, limit)
        files = []
        total = chars = 0
        scan = _ScanState()
        more = False
        for entry in self._walk(base, scan, (), self._check_cancelled):
            if not _glob_matches(self._match_path(base, entry), pattern):
                continue
            relative = self._relative(entry)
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
                "skipped_directories": scan.skipped_directories, "engine": "py"}

    def _search_text(self, query=None, queries=None, regex=False, **options):
        params = _SearchOptions(**options)
        terms = _search_terms(query, queries)
        if regex and (queries is not None or len(query) > 1024 or any(c in query for c in _OTHER_LINE_BREAKS)):
            raise ToolError("Regex requires a single-line query of 1..1024 characters.")
        base = self._path(params.path, read_only=True)
        if not base.exists():
            raise ToolError("Search path does not exist.", "NOT_FOUND")
        if base.is_dir() and (ctx := self._rg_context()) is not None:
            prefix = _glob_directory_prefix(params.include_glob)
            rg_result = rg_search_text(ctx, base, params, terms, regex=regex, prefix=prefix)
            if rg_result is not None:
                return rg_result
        if regex:
            from .regex_worker import regex_worker
            context = regex_worker(query, params.case_sensitive, self._check_cancelled)
        else:
            context = nullcontext()
        with context as worker:
            return self._scan_text(base, params, terms, worker)

    def _scan_text(self, base, params, terms, worker):
        check = worker.check if worker else self._check_cancelled
        page = _SearchPage(params)
        scan = _ScanState()
        needles = set(terms if params.case_sensitive else (term.casefold() for term in terms))
        literal = next(iter(needles)) if params.case_sensitive and len(needles) == 1 and not params.context_lines else None
        more = False
        for entry, relative, content in self._search_files(base, page, scan, check):
            if worker:
                hits = page.regex_hits(worker, content)
            else:
                hits = self._literal_hits(content, needles, params.case_sensitive, literal)
            if self._page_full(page, entry, relative, hits, check):
                more = True
                break
        truncated = more or scan.truncated
        result = {"ok": True, "files" if params.files_only else "matches": page.matches,
                  "next_offset": params.offset + len(page.matches), "truncated": truncated,
                  "scan_truncated": scan.truncated, "skipped_files": page.skipped,
                  "skipped_directories": scan.skipped_directories, "engine": "py"}
        top_files = summarize_top_files(page.matches, truncated=truncated, files_only=params.files_only)
        if top_files:
            result["top_files"] = top_files
        return result

    def _search_files(self, base, page, scan, check):
        include_glob, exclude_glob = page.options.include_glob, page.options.exclude_glob
        filter_paths = include_glob != "*" or bool(exclude_glob)
        directory_prefix = _glob_directory_prefix(include_glob)
        for entry in self._walk(base, scan, directory_prefix, check) if base.is_dir() else [base]:
            check()
            relative = None
            if filter_paths:
                matched = self._match_path(base, entry)
                if not _glob_matches(matched, include_glob) or (exclude_glob and _glob_matches(matched, exclude_glob)):
                    continue
                relative = self._relative(entry)
            try:
                _, content = self._read(entry)
            except (OSError, ToolError):
                page.skipped += 1
                continue
            check()
            yield entry, relative, content

    def _page_full(self, page, entry, relative, hits, check):
        params = page.options
        lines, matching_lines = hits
        excerpts = {}
        for number, line, column in matching_lines:
            check()
            page.count += 1
            if page.count <= params.offset:
                if params.files_only:
                    break
                continue
            if len(page.matches) >= params.limit:
                return True
            if relative is None:
                relative = self._relative(entry)
            item = relative
            if not params.files_only:
                item = {"path": relative, **search_excerpt(number, line, column, self.redact)}
                if params.context_lines:
                    item["context"] = self._context_rows(lines, number, params.context_lines, excerpts)
            size, units = search_item_cost(item, files_only=params.files_only)
            if page.matches and (page.chars + size > SEARCH_MAX_OUTPUT_CHARS or page.units + units > params.max_units):
                return True
            page.matches.append(item)
            page.chars += size
            page.units += units
            if params.files_only:
                break
        return False

    def _literal_hits(self, content, needles, case_sensitive, literal):
        searchable = content if case_sensitive else content.casefold()
        if not any(needle in searchable for needle in needles):
            return [], ()
        if (literal is not None and not any(char in content for char in _OTHER_LINE_BREAKS)
                and ("\r" not in content or content.count("\r") == content.count("\r\n"))):
            return [], _literal_matching_lines(content, literal)
        lines = content.splitlines()
        return lines, self._matching_lines(lines, needles, case_sensitive)

    def _context_rows(self, lines, number, radius, excerpts):
        rows = []
        for index in range(max(0, number - 1 - radius), min(len(lines), number + radius)):
            if index == number - 1:
                continue
            if index not in excerpts:
                excerpts[index] = search_excerpt(index + 1, lines[index], None, self.redact)
            rows.append(excerpts[index])
        return rows

    def _matching_lines(self, lines: list[str], needles: set[str], case_sensitive: bool):
        for number, line in enumerate(lines, 1):
            self._check_cancelled()
            haystack = line if case_sensitive else line.casefold()
            start = min((i for needle in needles if (i := haystack.find(needle)) >= 0), default=None)
            if start is not None:
                if len(haystack) != len(line):
                    start = _unfold_column(line, start)
                yield number, line, start


def _unfold_column(line, start):
    """Translate the first casefolded hit back to the original character, e.g. ß → ss."""
    for i, char in enumerate(line):
        start -= len(char.casefold())
        if start < 0:
            return i
    return len(line)
