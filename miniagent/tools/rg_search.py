"""Auto-detected ripgrep backend and stdlib .gitignore matching."""
from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading

from ..budget import token_units
from ..tool_errors import ToolError
from .files import (
    MAX_FILE_BYTES, MAX_OUTPUT_CHARS, _fit_line_fragment, _credential_directories,
    _in_credential_directory, _protected,
)


SEARCH_DEFAULT_LIMIT = 20
SEARCH_DEFAULT_TOKENS = 1_500
SEARCH_MAX_OUTPUT_CHARS = 14_000
SEARCH_MAX_OUTPUT_TOKENS = 3_500
SEARCH_TOP_FILES_LIMIT = 8


def search_excerpt(number, line, column, redact):
    """Use the same redacted, match-centred slice in rg and Python. None denotes context."""
    text = redact(line)
    budget = 100 if column is None else 160
    result = {"line": number, "text": text, "line_truncated": False}
    if len(text) <= budget * 3 and token_units(text) <= budget * 6:
        return result
    # Column refers to read_file's redacted text. Never slice the raw line for display.
    focus = column or 0
    if focus and text != line:
        prefix = redact(line[:focus])
        focus = len(prefix) if text.startswith(prefix) else 0
    before = text[max(0, focus - 144):focus][::-1]
    start = focus - len(_fit_line_fragment(before, 144, 48 * 6))
    if start:
        result["column"] = start
    result.update(text=_fit_line_fragment(text[start:start + budget * 3], budget * 3, budget * 6),
                  line_truncated=True)
    return result


def search_item_cost(item, *, files_only: bool) -> tuple[int, int]:
    if files_only:
        return len(item), token_units(item) + 2
    chars = len(item["path"])
    units = token_units(item["path"]) + 2
    if "column" in item:
        units += token_units(f"[column {item['column']}] …")
    for row in (item, *item.get("context", ())):
        chars += len(row["text"])
        units += token_units(row["text"]) + 2 * (len(str(row["line"])) + 3)
        if row.get("line_truncated"):
            units += token_units(" [truncated]")
    return chars, units


def summarize_top_files(matches: list, *, truncated: bool, files_only: bool) -> dict[str, int] | None:
    if not truncated or files_only or not matches:
        return None
    counts: dict[str, int] = {}
    for item in matches:
        path = item["path"]
        counts[path] = counts.get(path, 0) + 1
    if len(counts) == 1 and next(iter(counts.values())) < 10:
        return None
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:SEARCH_TOP_FILES_LIMIT]
    summary = dict(top)
    return summary if token_units(json.dumps(summary, ensure_ascii=False)) <= 200 * 6 else None


@dataclass(frozen=True)
class RgInfo:
    path: str
    pcre2: bool = False


@dataclass(frozen=True)
class RgContext:
    rg: RgInfo
    workspace: Path
    ignored_dirs: set[str]
    binary_suffixes: set[str]
    glob_matches: object
    redact: object
    check: object


_CACHE_UNSET = object()
_rg_cache: RgInfo | None | object = _CACHE_UNSET
_VERSION_RE = re.compile(r"\d+")


def reset_rg_cache() -> None:
    global _rg_cache
    _rg_cache = _CACHE_UNSET


def _version_key(path: Path) -> tuple[tuple[int, ...], float]:
    parts = [int(token) for token in _VERSION_RE.findall(str(path))]
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return tuple(parts), mtime


def _codex_rg_candidates(home: Path | None = None) -> list[Path]:
    codex = (home or Path.home()) / ".codex"
    if not codex.is_dir():
        return []
    exe = "rg.exe" if os.name == "nt" else "rg"
    patterns = (
        f"packages/app-server-daemon/releases/*/codex-path/{exe}",
        f"packages/*/releases/*/codex-path/{exe}",
        f"bin/{exe}",
    )
    found: dict[Path, None] = {}
    for pattern in patterns:
        try:
            for item in codex.glob(pattern):
                if item.is_file():
                    found[item] = None
        except OSError:
            continue
    return sorted(found, key=_version_key, reverse=True)


def _probe_rg(executable: str) -> RgInfo | None:
    try:
        completed = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or "ripgrep" not in completed.stdout.lower():
        return None
    return RgInfo(path=executable, pcre2="+pcre2" in completed.stdout)


def detect_rg() -> RgInfo | None:
    """Locate ripgrep from override, PATH, or Codex's bundled toolchain."""
    global _rg_cache
    if _rg_cache is not _CACHE_UNSET:
        return _rg_cache  # type: ignore[return-value]
    override = os.environ.get("MINIAGENT_RG_PATH")
    if override is not None:
        cleaned = override.strip()
        if cleaned.lower() in {"", "0", "off", "false", "none", "py", "python"}:
            _rg_cache = None
            return None
        _rg_cache = _probe_rg(cleaned)
        return _rg_cache
    candidates: list[str] = []
    if on_path := shutil.which("rg"):
        candidates.append(on_path)
    candidates.extend(str(item) for item in _codex_rg_candidates())
    for candidate in candidates:
        if info := _probe_rg(candidate):
            _rg_cache = info
            return info
    _rg_cache = None
    return None


@dataclass(frozen=True)
class _IgnoreRule:
    base: str
    pattern: str
    negated: bool
    dir_only: bool
    anchored: bool


def _parse_gitignore_line(base: str, raw: str) -> _IgnoreRule | None:
    line = raw.rstrip("\r\n")
    while line.endswith(" ") and not line.endswith("\\ "):
        line = line[:-1]
    if not line or line.startswith("#"):
        return None
    negated = line.startswith("!")
    if negated:
        line = line[1:]
    if line.startswith(r"\#") or line.startswith(r"\!"):
        line = line[1:]
    dir_only = line.endswith("/")
    if dir_only:
        line = line[:-1]
    if not line:
        return None
    anchored = line.startswith("/") or "/" in line
    if line.startswith("/"):
        line = line[1:]
    return _IgnoreRule(base=base, pattern=line, negated=negated, dir_only=dir_only, anchored=anchored)


def _match_segments(relative: str, pattern: str) -> bool:
    components = relative.split("/")
    states = {0}
    for token in pattern.split("/"):
        if token in {"", "."}:
            continue
        if token == "**":
            states = set(range(min(states), len(components) + 1)) if states else set()
        else:
            states = {i + 1 for i in states if i < len(components) and fnmatch.fnmatchcase(components[i], token)}
        if not states:
            return False
    return len(components) in states


def _rule_matches(rule: _IgnoreRule, rel: str, is_dir: bool) -> bool:
    if rule.base:
        prefix = rule.base + "/"
        if not rel.startswith(prefix):
            return False
        sub = rel[len(prefix):]
    else:
        sub = rel
    if rule.dir_only and not is_dir:
        # A directory-only rule also ignores files inside matching ancestor dirs.
        parts = sub.split("/")
        for index in range(1, len(parts)):
            if _rule_matches(rule, (rule.base + "/" if rule.base else "") + "/".join(parts[:index]), True):
                return True
        return False
    if rule.anchored:
        return _match_segments(sub, rule.pattern)
    return fnmatch.fnmatchcase(sub.rsplit("/", 1)[-1], rule.pattern)


class GitIgnore:
    """Lightweight stdlib .gitignore matcher supporting root and nested files."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self._rules: list[_IgnoreRule] = []
        self._loaded: set[Path] = set()
        self.load_dir(workspace)

    def load_dir(self, folder: Path) -> None:
        if folder in self._loaded:
            return
        self._loaded.add(folder)
        ignore_file = folder / ".gitignore"
        try:
            if ignore_file.is_symlink() or not ignore_file.is_file():
                return
            if ignore_file.stat().st_size > MAX_FILE_BYTES:
                return
            lines = ignore_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return
        base = "" if folder == self.workspace else folder.relative_to(self.workspace).as_posix()
        for raw in lines:
            if rule := _parse_gitignore_line(base, raw):
                self._rules.append(rule)

    def _has_negation_under(self, rel_dir: str) -> bool:
        prefix = rel_dir + "/"
        for rule in self._rules:
            if not rule.negated:
                continue
            full = f"{rule.base}/{rule.pattern}" if rule.base else rule.pattern
            if not rule.anchored or full.startswith(prefix) or prefix.startswith(full.split("*", 1)[0]):
                return True
        return False

    def is_ignored(self, relative: str, *, is_dir: bool) -> bool:
        if not self._rules:
            return False
        ignored = False
        for rule in self._rules:
            if _rule_matches(rule, relative, is_dir):
                ignored = not rule.negated
            elif is_dir and not rule.negated and rule.pattern.endswith("/**"):
                head = rule.pattern[:-3]
                if head and _rule_matches(_IgnoreRule(rule.base, head, False, True, rule.anchored), relative, True):
                    if not self._has_negation_under(relative):
                        ignored = True
        return ignored


def _safe_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items()
        if not re.search(r"api[_-]?key", k, re.IGNORECASE)
    }


def _common_rg_args(ignored_dirs: set[str], root: Path) -> list[str]:
    args = ["--hidden", "--color", "never", "-g", "!.git", "-g", "!.git/**"]
    # In a nested checkout --no-require-git lets outer ignores hide the entire project.
    if not (root / ".git").exists():
        args.append("--no-require-git")
    for name in sorted(ignored_dirs):
        if name != ".git":
            args.extend(["-g", f"!{name}", "-g", f"!{name}/**"])
    return args


def _normalize_rel(raw_path: str) -> str:
    rel = raw_path.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def _allowed_path(root: Path, rel: str, ignored_dirs: set[str], binary_suffixes: set[str],
                  cred_dirs: tuple[Path, ...]) -> bool:
    if not rel or ":" in rel:
        return False
    parts = tuple(rel.split("/"))
    if _protected(parts):
        return False
    if any(part.lower() in ignored_dirs for part in parts[:-1]):
        return False
    if Path(rel).suffix.lower() in binary_suffixes:
        return False
    candidate = root / rel
    try:
        if _in_credential_directory(candidate, cred_dirs):
            return False
    except ValueError:
        pass
    return True


def _start_watch(proc: subprocess.Popen, check) -> tuple[threading.Event, threading.Thread]:
    done = threading.Event()

    def watch():
        while not done.wait(0.05):
            try:
                check()
            except BaseException:
                try:
                    proc.kill()
                except OSError:
                    pass
                return

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return done, thread


def _finish_proc(proc: subprocess.Popen, done: threading.Event, thread: threading.Thread, check) -> tuple[int, str]:
    done.set()
    thread.join(timeout=1.0)
    try:
        stderr_bytes = proc.stderr.read() if proc.stderr else b""
    except OSError:
        stderr_bytes = b""
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    try:
        code = proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = proc.wait()
    check()
    return code, stderr_bytes.decode("utf-8", errors="replace")


def rg_find_files(ctx: RgContext, base: Path, pattern: str, offset: int, limit: int) -> dict:
    outside = not base.is_relative_to(ctx.workspace)
    run_root = base if outside else ctx.workspace
    target = "." if outside or base == ctx.workspace else base.relative_to(ctx.workspace).as_posix()
    command = [ctx.rg.path, "--files", "--sort", "path", *_common_rg_args(ctx.ignored_dirs, run_root), "--", target]
    proc = subprocess.Popen(
        command, cwd=run_root, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_safe_env(),
    )
    done, thread = _start_watch(proc, ctx.check)
    files: list[str] = []
    total = chars = 0
    more = False
    cred_dirs = _credential_directories()
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            ctx.check()
            rel = _normalize_rel(raw_line.decode("utf-8", errors="replace").rstrip("\r\n"))
            if not _allowed_path(run_root, rel, ctx.ignored_dirs, ctx.binary_suffixes, cred_dirs):
                continue
            if not ctx.glob_matches(rel, pattern):
                continue
            display = str(run_root / rel) if outside else rel
            total += 1
            if total <= offset:
                continue
            if len(files) >= limit or chars + len(display) > MAX_OUTPUT_CHARS:
                more = True
                proc.kill()
                break
            files.append(display)
            chars += len(display)
    finally:
        if proc.poll() is None:
            proc.kill()
        _finish_proc(proc, done, thread, ctx.check)
    return {
        "ok": True, "files": files, "next_offset": offset + len(files),
        "truncated": more, "scan_truncated": False, "skipped_directories": 0, "engine": "rg",
    }


def _rg_text(field: dict) -> str | None:
    if "text" in field:
        return field["text"].rstrip("\r\n")
    return None


def _build_rg_search_command(ctx: RgContext, root: Path, target: str, terms: list[str], params, regex: bool,
                             *, use_pcre2: bool = False) -> list[str]:
    # The collector buffers through 'end' for context. Keep one extra hit to prove more pages.
    count = 1 if params.files_only else min(MAX_FILE_BYTES, params.offset + params.limit + 1)
    command = [
        ctx.rg.path, "--json", "--sort", "path", "--max-count", str(count),
        "--max-filesize", str(MAX_FILE_BYTES),
        *_common_rg_args(ctx.ignored_dirs, root),
    ]
    if not params.case_sensitive:
        command.append("-i")
    if params.context_lines:
        command.extend(["-C", str(params.context_lines)])
    if regex:
        if use_pcre2:
            command.append("--pcre2")
        command.extend(["-e", terms[0]])
    else:
        command.append("-F")
        for term in terms:
            command.extend(["-e", term])
    command.extend(["--", target])
    return command


class _RgMatchCollector:
    """Collect per-file rg JSON events into MiniAgent's paginated match schema."""

    def __init__(self, params, ctx: RgContext, *, run_root: Path, outside: bool) -> None:
        self.params = params
        self.ctx = ctx
        self.run_root = run_root
        self.outside = outside
        self.cred_dirs = _credential_directories()
        self.matches: list = []
        self.count = 0
        self.chars = 0
        self.units = 0
        self.more = False
        self.file_rel: str | None = None
        self.skip_file = True
        self.file_hits: list[tuple[int, str, int]] = []
        self.file_context: dict[int, str] = {}

    def on_event(self, event: dict) -> bool:
        kind = event.get("type")
        data = event.get("data", {})
        if kind == "begin":
            self._begin(data)
        elif kind == "match" and not self.skip_file:
            return self._match(data)
        elif kind == "context" and not self.skip_file:
            self._context(data)
        elif kind == "end":
            return self._end()
        return False

    def _begin(self, data: dict) -> None:
        raw = _rg_text(data.get("path", {}))
        rel = _normalize_rel(raw) if raw is not None else ""
        self.file_rel = str(self.run_root / rel) if self.outside and rel else rel
        self.file_hits = []
        self.file_context = {}
        allowed = _allowed_path(
            self.run_root, rel, self.ctx.ignored_dirs, self.ctx.binary_suffixes, self.cred_dirs
        )
        if allowed and (self.params.include_glob != "*" or self.params.exclude_glob):
            allowed = self.ctx.glob_matches(rel, self.params.include_glob) and not (
                self.params.exclude_glob and self.ctx.glob_matches(rel, self.params.exclude_glob)
            )
        self.skip_file = not allowed

    def _match(self, data: dict) -> bool:
        text = _rg_text(data.get("lines", {}))
        line_no = data.get("line_number")
        if text is None or not isinstance(line_no, int):
            self.skip_file = True
            return False
        if self.params.files_only:
            self.skip_file = True
            return self._emit_file_only()
        submatches = data.get("submatches")
        byte = submatches[0]["start"] if submatches else 0
        column = byte if text.isascii() else len(text.encode("utf-8")[:byte].decode("utf-8", "ignore"))
        self.file_hits.append((line_no, text, column))
        if self.params.context_lines:
            self.file_context[line_no] = text
        return False

    def _context(self, data: dict) -> None:
        text = _rg_text(data.get("lines", {}))
        line_no = data.get("line_number")
        if text is not None and isinstance(line_no, int):
            self.file_context[line_no] = text

    def _emit_file_only(self) -> bool:
        assert self.file_rel is not None
        self.count += 1
        if self.count <= self.params.offset:
            return False
        size, units = search_item_cost(self.file_rel, files_only=True)
        if len(self.matches) >= self.params.limit or (
            self.matches and (self.chars + size > SEARCH_MAX_OUTPUT_CHARS or self.units + units > self.params.max_units)
        ):
            self.more = True
            return True
        self.matches.append(self.file_rel)
        self.chars += size
        self.units += units
        return False

    def _end(self) -> bool:
        if self.params.files_only or self.skip_file or not self.file_hits or self.file_rel is None:
            return False
        ctx_radius = self.params.context_lines
        for line_no, line_text, column in self.file_hits:
            self.count += 1
            if self.count <= self.params.offset:
                continue
            if len(self.matches) >= self.params.limit:
                self.more = True
                return True
            item = {"path": self.file_rel, **search_excerpt(line_no, line_text, column, self.ctx.redact)}
            if ctx_radius:
                ctx = [
                    search_excerpt(n, self.file_context[n], None, self.ctx.redact)
                    for n in range(max(1, line_no - ctx_radius), line_no + ctx_radius + 1)
                    if n != line_no and n in self.file_context
                ]
                item["context"] = ctx
            size, units = search_item_cost(item, files_only=False)
            if self.matches and (
                self.chars + size > SEARCH_MAX_OUTPUT_CHARS or self.units + units > self.params.max_units
            ):
                self.more = True
                return True
            self.matches.append(item)
            self.chars += size
            self.units += units
        return False


def _search_target(workspace: Path, base: Path, prefix: tuple[str, ...]) -> str | None:
    rel_base = () if base == workspace else base.relative_to(workspace).parts
    if not prefix:
        return "." if not rel_base else "/".join(rel_base)
    if len(prefix) >= len(rel_base) and prefix[:len(rel_base)] == rel_base:
        narrowed = workspace.joinpath(*prefix)
        return "/".join(prefix) if narrowed.exists() else None
    if len(rel_base) > len(prefix) and rel_base[:len(prefix)] == prefix:
        return "/".join(rel_base)
    return None


def _run_rg_json(ctx: RgContext, run_root: Path, command: list[str], collector: _RgMatchCollector) -> tuple[int, str]:
    proc = subprocess.Popen(
        command, cwd=run_root, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_safe_env(),
    )
    done, thread = _start_watch(proc, ctx.check)
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            ctx.check()
            try:
                event = json.loads(raw_line)
            except ValueError:
                continue
            if collector.on_event(event):
                proc.kill()
                break
    finally:
        if proc.poll() is None:
            proc.kill()
        code, stderr = _finish_proc(proc, done, thread, ctx.check)
    return code, stderr


def _needs_pcre2(stderr: str) -> bool:
    lower = stderr.lower()
    return "pcre2" in lower or "look-around" in lower or "backreference" in lower


def _check_rg_error(code: int, stderr: str, *, regex: bool, more: bool) -> None:
    if code != 2 or more or not regex:
        return
    lower = stderr.lower()
    if any(token in lower for token in ("regex parse error", "pcre2: error", "unclosed", "invalid")):
        raise ToolError(stderr.strip() or "Invalid regular expression.", "INVALID_REGEX")


def rg_search_text(ctx: RgContext, base: Path, params, terms: list[str], *,
                   regex: bool, prefix: tuple[str, ...]) -> dict | None:
    outside = not base.is_relative_to(ctx.workspace)
    run_root = base if outside else ctx.workspace
    target = _search_target(run_root, base, prefix)
    if target is None:
        return {
            "ok": True, "files" if params.files_only else "matches": [],
            "next_offset": params.offset, "truncated": False, "scan_truncated": False,
            "skipped_files": 0, "skipped_directories": 0, "engine": "rg",
        }
    collector = _RgMatchCollector(params, ctx, run_root=run_root, outside=outside)
    command = _build_rg_search_command(ctx, run_root, target, terms, params, regex, use_pcre2=False)
    code, stderr = _run_rg_json(ctx, run_root, command, collector)
    if code == 2 and not collector.more and regex and _needs_pcre2(stderr):
        if not ctx.rg.pcre2:
            return None
        collector = _RgMatchCollector(params, ctx, run_root=run_root, outside=outside)
        command = _build_rg_search_command(ctx, run_root, target, terms, params, regex, use_pcre2=True)
        code, stderr = _run_rg_json(ctx, run_root, command, collector)
    _check_rg_error(code, stderr, regex=regex, more=collector.more)
    result = {
        "ok": True,
        "files" if params.files_only else "matches": collector.matches,
        "next_offset": params.offset + len(collector.matches),
        "truncated": collector.more,
        "scan_truncated": False,
        "skipped_files": 0,
        "skipped_directories": 0,
        "engine": "rg",
    }
    top_files = summarize_top_files(collector.matches, truncated=collector.more, files_only=params.files_only)
    if top_files:
        result["top_files"] = top_files
    return result
