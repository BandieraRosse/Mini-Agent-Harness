"""Lightweight symbol extraction for Python and C/C++/header/GLSL source files."""
from __future__ import annotations

import ast
import re
from pathlib import Path

PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
C_LIKE_SUFFIXES = frozenset({
    ".c", ".h", ".inc", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx",
    ".glsl", ".vert", ".frag", ".geom", ".comp", ".tesc", ".tese",
})
SUPPORTED_SUFFIXES = PYTHON_SUFFIXES | C_LIKE_SUFFIXES

_CONTROL_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "else", "do", "catch", "try", "return",
    "sizeof", "typeof", "alignof", "static_assert", "_Static_assert", "decltype",
})
_DEFINE_RE = re.compile(r"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_][A-Za-z0-9_]*)")
_CONTAINER_RE = re.compile(r"^\s*(?:extern\s+\"[^\"]*\"|namespace(?:\s+[A-Za-z_][A-Za-z0-9_:]*)?)\s*$")
_AGGREGATE_RE = re.compile(
    r"\b(?:typedef\s+)?(struct|union|enum(?:\s+class)?|class)\b(?:\s+__attribute__\s*\([^)]*\))?(?:\s+([A-Za-z_][A-Za-z0-9_]*))?"
)
_GLSL_BLOCK_RE = re.compile(
    r"\b(?:uniform|buffer|in|out|shared)\s+([A-Za-z_][A-Za-z0-9_]*)\s*$"
)
_FUNC_PTR_TYPEDEF_RE = re.compile(r"\(\s*\*\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*\(")
_IDENT_TAIL_RE = re.compile(r"([A-Za-z_~][A-Za-z0-9_:]*(?:\s*::\s*[A-Za-z_~][A-Za-z0-9_]*)?)\s*$")


def _bound(text: str, limit: int = 1000) -> str:
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


def _consume_string(source: str, index: int, quote: str, out: list[str]) -> int:
    length = len(source)
    out.append(quote)
    index += 1
    while index < length:
        c = source[index]
        if c == "\\" and index + 1 < length:
            out.append("\n" if source[index + 1] == "\n" else "  ")
            index += 2
            continue
        if c == quote:
            out.append(quote)
            return index + 1
        out.append("\n" if c == "\n" else " ")
        index += 1
    return index


def _strip_comments_and_strings(source: str) -> str:
    """Replace comments and string/char bodies with spaces while preserving newlines."""
    out: list[str] = []
    index, length = 0, len(source)
    while index < length:
        ch = source[index]
        nxt = source[index + 1] if index + 1 < length else ""
        if ch == "/" and nxt == "/":
            end = source.find("\n", index)
            if end == -1:
                out.append(" " * (length - index))
                break
            out.append(" " * (end - index))
            index = end
        elif ch == "/" and nxt == "*":
            end = source.find("*/", index + 2)
            stop = length if end == -1 else end + 2
            out.append("".join("\n" if c == "\n" else " " for c in source[index:stop]))
            index = stop
        elif ch in ('"', "'"):
            index = _consume_string(source, index, ch, out)
        else:
            out.append(ch)
            index += 1
    return "".join(out)


def _extract_macros(source: str) -> list[tuple[str, str, int, int]]:
    lines = source.splitlines()
    found: list[tuple[str, str, int, int]] = []
    index, total = 0, len(lines)
    while index < total:
        match = _DEFINE_RE.match(lines[index])
        if not match:
            index += 1
            continue
        start = index + 1
        end = start
        while index < total and lines[index].rstrip().endswith("\\"):
            index += 1
            end = min(total, index + 1)
        found.append((_bound(match.group(1)), "macro", start, end))
        index += 1
    return found


def _drop_preprocessor_lines(cleaned: str) -> str:
    lines = cleaned.splitlines(keepends=True)
    result: list[str] = []
    continuing = False
    for line in lines:
        stripped = line.lstrip(" \t")
        if continuing or stripped.startswith("#"):
            continuing = line.rstrip("\r\n").rstrip().endswith("\\")
            result.append("\n" if line.endswith("\n") else "")
        else:
            result.append(line)
    return "".join(result)


def _parse_typedef_name(stmt: str) -> str | None:
    if m := _FUNC_PTR_TYPEDEF_RE.search(stmt):
        return m.group(1)
    cleaned = re.sub(r"\[[^\]]*\]", "", stmt).strip()
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", cleaned)
    return tokens[-1] if len(tokens) >= 2 else None


def _find_matching_paren(text: str, close_index: int) -> int:
    depth = 0
    for idx in range(close_index, -1, -1):
        ch = text[idx]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _function_name_from_header(header: str) -> str | None:
    if "=" in header.split("(")[0]:
        return None
    trimmed = re.sub(r"\b(?:const|volatile|noexcept|override|final)\b\s*$", "", header.strip()).strip()
    while trimmed.endswith(")") and re.search(r"\b(?:__attribute__|noexcept|throw)\s*\([^()]*\)\s*$", trimmed):
        trimmed = re.sub(r"\b(?:__attribute__|noexcept|throw)\s*\([^()]*\)\s*$", "", trimmed).strip()
    if not trimmed.endswith(")"):
        return None
    open_idx = _find_matching_paren(trimmed, len(trimmed) - 1)
    if open_idx <= 0:
        return None
    before = trimmed[:open_idx].strip()
    match = _IDENT_TAIL_RE.search(before)
    if not match:
        return None
    name = re.sub(r"\s+", "", match.group(1))
    leaf = name.split("::")[-1]
    if leaf in _CONTROL_KEYWORDS or not leaf:
        return None
    return name


def _classify_block(header: str, trailer: str) -> tuple[str, str] | None:
    text = header.strip()
    if not text:
        return None
    if agg := _AGGREGATE_RE.search(text):
        kind = agg.group(1).split()[0]
        tag = agg.group(2)
        alias = None
        if trailer:
            alias_match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:,|\[\d*\]|\s)*;", trailer)
            if alias_match:
                alias = alias_match.group(1)
        name = alias or tag
        return (name, kind) if name else None
    if glsl := _GLSL_BLOCK_RE.search(text):
        return glsl.group(1), "struct"
    if fn_name := _function_name_from_header(text):
        return fn_name, "function"
    return None


def _line_number(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _first_non_ws(text: str, start: int, end: int) -> int:
    while start < end and text[start].isspace():
        start += 1
    return start


def _record_closed_block(body: str, index: int, header: str, start_line: int, found: list) -> None:
    end_line = _line_number(body, index)
    trailer_end = body.find(";", index + 1, min(len(body), index + 200))
    trailer = body[index + 1:trailer_end + 1] if trailer_end != -1 else ""
    if classified := _classify_block(header, trailer):
        name, kind = classified
        found.append((_bound(name), kind, start_line, end_line))


def _record_typedef(body: str, stmt_start: int, index: int, found: list) -> None:
    stmt = body[stmt_start:index].strip()
    if stmt.startswith("typedef") and len(stmt) > 7 and stmt[7].isspace():
        if alias := _parse_typedef_name(stmt):
            pos = _first_non_ws(body, stmt_start, index)
            found.append((_bound(alias), "typedef", _line_number(body, pos), _line_number(body, index)))


def _open_brace(body: str, index: int, stmt_start: int, depth: int, block_stack: list) -> tuple[int, int]:
    if depth > 0:
        return depth + 1, stmt_start
    header = body[stmt_start:index]
    is_container = bool(_CONTAINER_RE.match(header))
    start_line = _line_number(body, _first_non_ws(body, stmt_start, index))
    block_stack.append((header, start_line, is_container))
    return (0, index + 1) if is_container else (1, stmt_start)


def _extract_c_blocks_and_typedefs(cleaned: str, check_cancelled) -> list[tuple[str, str, int, int]]:
    body = _drop_preprocessor_lines(cleaned)
    found: list[tuple[str, str, int, int]] = []
    depth, stmt_start = 0, 0
    block_stack: list[tuple[str, int, bool]] = []
    for index, ch in enumerate(body):
        if index % 4096 == 0:
            check_cancelled()
        if ch == "{":
            depth, stmt_start = _open_brace(body, index, stmt_start, depth, block_stack)
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and block_stack and not block_stack[-1][2]:
                    header, start_line, _ = block_stack.pop()
                    _record_closed_block(body, index, header, start_line, found)
                    stmt_start = index + 1
            elif block_stack and block_stack[-1][2]:
                block_stack.pop()
                stmt_start = index + 1
        elif ch == ";" and depth == 0:
            _record_typedef(body, stmt_start, index, found)
            stmt_start = index + 1
    return found


def list_c_symbols(source: str, offset: int, limit: int, max_chars: int, check_cancelled) -> tuple[list[list], bool]:
    cleaned = _strip_comments_and_strings(source)
    entries = _extract_macros(source) + _extract_c_blocks_and_typedefs(cleaned, check_cancelled)
    entries.sort(key=lambda item: (item[2], item[3], item[0]))
    symbols: list[list] = []
    chars = 0
    for idx, (name, kind, start, end) in enumerate(entries):
        if idx < offset:
            continue
        if len(symbols) >= limit or chars + len(name) > max_chars:
            return symbols, True
        symbols.append([name, kind, start, end])
        chars += len(name)
    return symbols, False


def list_python_symbols(source: str, filename: str, offset: int, limit: int, max_chars: int, check_cancelled) -> tuple[list[list], bool]:
    tree = ast.parse(source, filename=filename)
    symbols: list[list] = []
    count = chars = 0
    stack = [(ast.iter_child_nodes(tree), "")]
    while stack:
        check_cancelled()
        children, parent = stack[-1]
        node = next(children, None)
        if node is None:
            stack.pop()
            continue
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = _bound(f"{parent}.{node.name}" if parent else node.name)
            parent = name
            count += 1
            if count > offset:
                if len(symbols) >= limit or chars + len(name) > max_chars:
                    return symbols, True
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                symbols.append([name, kind, start, node.end_lineno])
                chars += len(name)
        stack.append((ast.iter_child_nodes(node), parent))
    return symbols, False


def is_supported_path(path: Path) -> bool:
    return path.suffix.lower() in SUPPORTED_SUFFIXES
