"""Multi-edit matching, preflight validation and diagnostics for edit_file."""
from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
import uuid

from ..tool_errors import ToolError, tool_failure

MAX_PREFLIGHTS = 8
MAX_PREFLIGHT_BYTES = 8 * 1024 * 1024
MAX_DIAGNOSTICS = 5
MAX_EDITS = 64
CONTEXT_RADIUS = 10
MULTI_CONTEXT_RADIUS = 4
CANDIDATE_RADIUS = 1
MAX_CONTEXT_LINE_CHARS = 240
MAX_CONTEXT_CHARS = 2000
MAX_MULTI_CONTEXT_CHARS = 2400
PUNCT = str.maketrans("“”‘’—–−\u00a0", "\"\"''--- ")


@dataclass
class Preflight:
    scope: tuple
    target: Path
    original: bytes
    items: list
    indices: list
    size: int

    def correct(self, original, corrections):
        if self.original != original:
            raise ToolError('File changed since preflight. Reread and submit the full batch.', 'EDIT_CONFLICT')
        if len(corrections) != len(self.indices):
            raise ToolError('Supply exactly one correction per failed index in order. Resubmit the full batch.')
        for index, item in zip(self.indices, corrections):
            self.items[index] = item
        return self.items


def remember_preflight(cache, scope, target, original, items, failure):
    indices = failure.get('failed_indices', [])
    if not 0 < len(indices) < len(items):
        return
    # Budget the snapshot and worst-case Unicode storage; object counts are bounded separately.
    size = len(original) + 4 * sum(len(e['old_text']) + len(e['new_text']) for e in items)
    if size > MAX_PREFLIGHT_BYTES:
        return
    while len(cache) >= MAX_PREFLIGHTS or size + sum(p.size for p in cache.values()) > MAX_PREFLIGHT_BYTES:
        del cache[next(iter(cache))]
    token = uuid.uuid4().hex[:16]
    cache[token] = Preflight(scope, target, original, [dict(e) for e in items], indices.copy(), size)
    failure['reuse'] = token


@dataclass(frozen=True)
class _Line:
    start: int
    body_end: int
    end: int
    body: str
    eol: str


def newline_of(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def validate_edits(edits: list, max_bytes: int) -> list[tuple[str, str, int | None]]:
    if not isinstance(edits, list) or not edits:
        raise ToolError("edits must be a non-empty array of {old_text, new_text} objects.")
    if len(edits) > MAX_EDITS:
        raise ToolError(f"Too many edits in one call (maximum {MAX_EDITS}).")
    parsed = []
    total = 0
    for index, item in enumerate(edits):
        if not isinstance(item, dict) or set(item) - {'line'} != {'old_text', 'new_text'}:
            raise ToolError(f"edits[{index}] requires old_text, new_text and optional line.")
        line = item.get('line')
        if 'line' in item and (type(line) is not int or line < 1):
            raise ToolError(f'edits[{index}].line must be a positive integer.')
        old_text, new_text = item["old_text"], item["new_text"]
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            raise ToolError(f"edits[{index}].old_text and new_text must be strings.")
        if not old_text:
            raise ToolError(f"edits[{index}].old_text must not be empty.")
        total += len(old_text) + len(new_text)
        if total > max_bytes * 2:
            raise ToolError("Combined edits exceed the file size limit.")
        parsed.append((old_text, new_text, line))
    return parsed


def _split_lines(content: str) -> list[_Line]:
    rows: list[_Line] = []
    offset = 0
    for raw in content.splitlines(keepends=True):
        body = raw.rstrip("\r\n")
        eol = raw[len(body):]
        rows.append(_Line(offset, offset + len(body), offset + len(raw), body, eol))
        offset += len(raw)
    return rows


def _line_number(content: str, offset: int) -> int:
    return content.count("\n", 0, offset) + 1


def _find_all(haystack: str, needle: str, row: _Line | None) -> list[int]:
    hits: list[int] = []
    pos = haystack.find(needle, row.start if row else 0)
    while pos >= 0 and (row is None or pos < row.end):
        hits.append(pos)
        if len(hits) >= 6:
            break
        pos = haystack.find(needle, pos + 1)
    return hits


def _lines_match_at(rows: list[_Line], start: int, expected: list[tuple[str, bool]]) -> bool:
    last = len(expected) - 1
    for offset, (exp_body, exp_nl) in enumerate(expected):
        row = rows[start + offset]
        if row.body.rstrip(" \t") != exp_body:
            return False
        if (exp_nl or offset < last) and not row.eol:
            return False
    return True


def _match_rstrip_lines(rows: list[_Line], old_text: str, line=None) -> list[tuple[int, int]]:
    norm = old_text.replace("\r\n", "\n")
    parts = norm.splitlines(keepends=True)
    if not parts:
        return []
    expected = [(p.rstrip("\n").rstrip(" \t"), p.endswith("\n")) for p in parts]
    count = len(expected)
    if count == 1 and not expected[0][1] and not expected[0][0]:
        return []
    hits: list[tuple[int, int]] = []
    start_at = line - 1 if line else 0
    stop = min(line or len(rows), len(rows) - count + 1)
    for start in range(start_at, stop):
        if _lines_match_at(rows, start, expected):
            last_row = rows[start + count - 1]
            span_end = last_row.end if expected[-1][1] else last_row.body_end
            hits.append((rows[start].start, span_end))
            if len(hits) >= 6:
                break
    return hits


def _locate_one(content: str, rows: list[_Line], old_text: str, file_nl: str, redact, line=None):
    if line and line > len(rows):
        return None, {'reason': 'not_found', 'near_line': len(rows), 'past_eof': True}
    row = rows[line - 1] if line else None
    # Level 1: exact literal match.
    hits = _find_all(content, old_text, row)
    if len(hits) == 1:
        return (hits[0], hits[0] + len(old_text)), None
    if len(hits) > 1:
        return None, {"reason": "ambiguous", "candidate_lines": [_line_number(content, pos) for pos in hits[:5]]}

    # Level 2: LF/CRLF normalized match.
    normalized = old_text.replace("\r\n", "\n").replace("\n", file_nl)
    if normalized != old_text:
        hits = _find_all(content, normalized, row)
        if len(hits) == 1:
            return (hits[0], hits[0] + len(normalized)), None
        if len(hits) > 1:
            return None, {"reason": "ambiguous", "candidate_lines": [_line_number(content, pos) for pos in hits[:5]]}

    # Level 3: line-based trailing whitespace normalization (bounded to full lines).
    spans = _match_rstrip_lines(rows, old_text, line)
    if len(spans) == 1:
        return spans[0], None
    if len(spans) > 1:
        return None, {"reason": "ambiguous", "candidate_lines": [_line_number(content, s) for s, _ in spans[:5]]}

    return None, {"reason": "not_found", **_nearest(rows, old_text, redact)}


def _normal(text: str) -> str:
    return text[:240].strip().translate(PUNCT)


def _candidate_positions(rows: list[_Line], probe: list[str]) -> list[int]:
    if len(rows) <= 200:
        return list(range(len(rows)))
    candidates: set[int] = set()
    for offset, line in enumerate(probe):
        norm = _normal(line)
        if not norm:
            continue
        prefix = norm.split("(", 1)[0][:12]
        for idx, row in enumerate(rows):
            if idx >= offset and _normal(row.body).startswith(prefix):
                candidates.add(idx - offset)
                if len(candidates) >= 64:
                    return sorted(candidates)
    return sorted(candidates)


def _first_diff(rows: list[_Line], probe: list[str], nearest: int, redact) -> dict:
    for offset, exp in enumerate(probe):
        idx = nearest + offset
        if idx >= len(rows):
            return {"near_line": idx + 1, "expected": redact(exp)[:160], "past_eof": True}
        if rows[idx].body != exp:
            return {"near_line": idx + 1, "expected": redact(exp)[:160], "actual": redact(rows[idx].body)[:160]}
    return {"near_line": nearest + 1, "expected": redact(probe[0])[:160], "actual": redact(rows[nearest].body)[:160]}


def _nearest(rows: list[_Line], old_text: str, redact) -> dict:
    probe = [line for line in old_text.replace("\r\n", "\n").split("\n")][:8]
    if not probe or not rows:
        return {"expected": redact(old_text)[:160]}
    best, nearest = 0.35, None
    for pos in _candidate_positions(rows, probe):
        window = list(zip(probe, rows[pos:pos + len(probe)]))
        if not window:
            continue
        score = sum(SequenceMatcher(None, _normal(exp), _normal(row.body)).ratio()
                    for exp, row in window) / len(probe)
        if score > best:
            best, nearest = score, pos
    return {"expected": redact(probe[0])[:160]} if nearest is None else _first_diff(rows, probe, nearest, redact)


def _merge_intervals(intervals: list[tuple[int, int]], total: int) -> list[tuple[int, int]]:
    clamped = sorted((max(1, start), min(total, end)) for start, end in intervals if start <= total and end >= 1)
    merged: list[tuple[int, int]] = []
    for start, end in clamped:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _render_intervals(rows: list[_Line], intervals: list[tuple[int, int]], redact, max_chars: int) -> str:
    merged = _merge_intervals(intervals, len(rows))
    if not merged:
        return ""
    parts: list[str] = []
    used = 0
    for block_index, (start, end) in enumerate(merged):
        if block_index > 0:
            if used + 4 > max_chars:
                break
            parts.append("...")
            used += 4
        for line_no in range(start, end + 1):
            body = redact(rows[line_no - 1].body)
            if len(body) > MAX_CONTEXT_LINE_CHARS:
                body = body[:MAX_CONTEXT_LINE_CHARS] + "…"
            rendered = f"{line_no}: {body}"
            cost = len(rendered) + (1 if parts else 0)
            if used + cost > max_chars:
                if parts and parts[-1] != "...":
                    parts.append("...")
                return "\n".join(parts)
            parts.append(rendered)
            used += cost
    return "\n".join(parts)


def _failure_context(rows: list[_Line], failures: list[dict], redact) -> str:
    if not rows:
        return ""
    single = len(failures) == 1
    radius = CONTEXT_RADIUS if single else MULTI_CONTEXT_RADIUS
    intervals: list[tuple[int, int]] = []
    for item in failures[:MAX_DIAGNOSTICS]:
        if item.get("reason") == "ambiguous":
            for line_no in item.get("candidate_lines", ())[:5]:
                intervals.append((line_no - CANDIDATE_RADIUS, line_no + CANDIDATE_RADIUS))
        elif "near_line" in item:
            line_no = min(item["near_line"], len(rows))
            intervals.append((line_no - radius, line_no + radius))
    return _render_intervals(rows, intervals, redact, MAX_CONTEXT_CHARS if single else MAX_MULTI_CONTEXT_CHARS)


def _adapt_replacement(matched: str, new_text: str, file_nl: str) -> str:
    target_nl = "\r\n" if "\r\n" in matched else ("\n" if "\n" in matched else file_nl)
    return new_text.replace("\r\n", "\n").replace("\n", target_nl)


def _overlap_failure(rel_path: str, first: tuple, second: tuple, content: str) -> dict:
    _, _, idx_a, _ = first
    start_b, _, idx_b, _ = second
    line = _line_number(content, start_b)
    return tool_failure(
        "EDIT_CONFLICT",
        f"{rel_path}: edits[{idx_a}] and edits[{idx_b}] overlap near line {line}.",
        path=rel_path,
        edit_index=idx_b, reason='overlap', conflicting_indices=[idx_a, idx_b],
        near_line=line,
        files_modified=False,
    )


def apply_edits(content: str, rel_path: str, edits: list, redact=lambda s: s) -> tuple[str | None, dict | None]:
    if not content:
        return None, tool_failure(
            "EDIT_CONFLICT",
            f"{rel_path}: file is empty; use write_file to write content.",
            path=rel_path, reason='empty',
            files_modified=False,
        )
    rows = _split_lines(content)
    file_nl = newline_of(content)
    located: list[tuple[int, int, int, str]] = []
    failures: list[dict] = []
    for index, (old_text, new_text, *line) in enumerate(edits):
        span, error = _locate_one(content, rows, old_text, file_nl, redact, *line)
        if error is not None:
            failures.append({"edit_index": index, **error})
            continue
        start, end = span
        located.append((start, end, index, _adapt_replacement(content[start:end], new_text, file_nl)))

    if failures:
        first = failures[0]
        context = _failure_context(rows, failures, redact)
        covered = bool(context) and _covers_failures(context, failures)
        detail = _format_failure(rel_path, first, len(failures), covered)
        extra = {
            "path": rel_path,
            "edit_index": first["edit_index"],
            "failed_count": len(failures), 'reason': first['reason'],
            'failed_indices': [item['edit_index'] for item in failures],
            "files_modified": False,
        }
        for key in ("near_line", "candidate_lines", "expected", "actual"):
            if key in first:
                extra[key] = first[key]
        if len(failures) > 1:
            extra["failed_edits"] = failures[:MAX_DIAGNOSTICS]
        if context:
            extra['context'] = context
            if covered:
                extra['next_action'] = 'Use the context snippet to correct old_text or specify its exact starting line; reread if needed.'
                extra['context_complete'] = True
        return None, tool_failure("EDIT_CONFLICT", detail, **extra)

    located.sort(key=lambda item: (item[0], item[1]))
    for prev, curr in zip(located, located[1:]):
        if prev[1] > curr[0]:
            return None, _overlap_failure(rel_path, prev, curr, content)

    parts: list[str] = []
    cursor = 0
    for start, end, _, replacement in located:
        parts.append(content[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(content[cursor:])
    return "".join(parts), None


def _covers_failures(context, failures):
    if len(failures) > MAX_DIAGNOSTICS:
        return False
    visible = {int(n) for line in context.splitlines() if (n := line.partition(':')[0]).isdigit()
               and not line.endswith('…')}
    for item in failures:
        anchors = item.get('candidate_lines') or [item.get('near_line')]
        if item.get('past_eof') or len(anchors) >= 5 or not visible.issuperset(anchors):
            return False
    return True


def _format_failure(rel_path: str, first: dict, count: int, has_context: bool = False) -> str:
    idx = first["edit_index"]
    reason = first["reason"]
    if reason == "ambiguous":
        lines = ", ".join(str(n) for n in first.get("candidate_lines", ()))
        base = f"{rel_path}: edits[{idx}].old_text matched multiple locations (lines {lines}); include more context."
    else:
        near = f" near line {first['near_line']}" if "near_line" in first else ""
        hint = "use context below or reread before retrying." if has_context else "reread the file before retrying."
        base = f"{rel_path}: edits[{idx}].old_text not found{near}; {hint}"
    if count > 1:
        base += f" ({count} edits failed; no changes were written.)"
    return base
