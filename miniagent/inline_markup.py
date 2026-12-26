"""Compatibility for OpenAI PUA inline citations and entity markup.

Level 1 resolves aligned Responses ``annotations`` onto ``\ue200cite...\ue201`` spans
as readable Markdown links. Level 2 degrades unaligned PUA directives safely in
assistant display and outbound replay without touching code spans, user input,
or tool outputs.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from .native_search import CITATION_TYPES
from .security import StreamRedactor

START = "\ue200"
END = "\ue201"
SEP = "\ue202"
MAX_STREAM_HOLD = 512

CITATION_DIRECTIVES = frozenset({"cite", "filecite"})
STRIP_DIRECTIVES = frozenset({"cite", "filecite", "navlist", "image_group"})

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_INLINE_CODE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_TOKEN = re.compile(r"\ue200(?P<kind>[a-z][a-z0-9_]*)\ue202(?P<body>[^\ue200\ue201]*)\ue201")
_AFTER_STRIP = frozenset(" \t\r\n.,;:!?)]}。，；：！？）】》")
_NO_LEAD_SPACE = frozenset(" \t\r\n([（【「『“‘\"'")


def _iter_prose_spans(text: str):
    """Yield (start, end, is_code) slices covering *text* while skipping Markdown code."""
    fence = None
    offset = 0
    for line in text.splitlines(keepends=True):
        end = offset + len(line)
        match = _FENCE.fullmatch(line.rstrip("\r\n"))
        if fence is not None:
            yield offset, end, True
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                fence = None
        elif match and (match[1][0] == "~" or "`" not in match[2]):
            fence = match[1]
            yield offset, end, True
        else:
            yield from _split_inline_code(line, offset)
        offset = end


def _split_inline_code(line: str, base: int):
    pos = 0
    for match in _INLINE_CODE.finditer(line):
        if match.start() > pos:
            yield base + pos, base + match.start(), False
        yield base + match.start(), base + match.end(), True
        pos = match.end()
    if pos < len(line):
        yield base + pos, base + len(line), False


def _safe_link_url(value) -> str:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return ""
    if not value.isprintable() or any(c.isspace() for c in value):
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc or "\\" in parts.netloc:
        return ""
    encoded = value.replace("(", "%28").replace(")", "%29")
    return encoded if len(encoded) <= 1024 else ""


def _link_label(title, href: str) -> str:
    if isinstance(title, str):
        cleaned = " ".join(c for c in "".join(ch if ch.isprintable() else " " for ch in title).split())
        cleaned = cleaned.replace("[", "(").replace("]", ")").strip()
        if cleaned:
            return cleaned[:59].rstrip() + "…" if len(cleaned) > 60 else cleaned
    host = (urlsplit(href).hostname or "").lower().removeprefix("www.")
    return host or "source"


def _collect_indexed_annotations(annotations, length: int) -> list[tuple[int, int, str, str]]:
    parsed = []
    for ref in annotations if isinstance(annotations, list) else ():
        if not isinstance(ref, dict) or ref.get("type") not in CITATION_TYPES:
            continue
        start, end = ref.get("start_index"), ref.get("end_index")
        if type(start) is not int or type(end) is not int or not (0 <= start < end <= length):
            continue
        href = _safe_link_url(ref.get("url"))
        if href:
            parsed.append((start, end, _link_label(ref.get("title"), href), href))
    return parsed


def _aligned_links(m_start: int, m_end: int, parsed: list, claimed: set[int]) -> list[tuple[str, str]]:
    exact = [i for i, (a_start, a_end, _, _) in enumerate(parsed) if m_start <= a_start < a_end <= m_end]
    chosen = exact
    if not chosen:
        chosen = [i for i, (a_start, a_end, _, _) in enumerate(parsed)
                  if i not in claimed and a_start < m_start and a_end in (m_start, m_end)]
    claimed.update(chosen)
    seen = {}
    for index in chosen:
        _, _, label, href = parsed[index]
        seen.setdefault(href, label)
    return [(label, href) for href, label in seen.items()]


def _resolve_segment(text: str, seg_start: int, seg_end: int, parsed: list, claimed: set[int]) -> str:
    segment = text[seg_start:seg_end]
    out = []
    pos = 0
    for match in _TOKEN.finditer(segment):
        out.append(segment[pos:match.start()])
        m_start, m_end = seg_start + match.start(), seg_start + match.end()
        links = _aligned_links(m_start, m_end, parsed, claimed) if match["kind"] in CITATION_DIRECTIVES else []
        if links:
            prev = out[-1][-1] if out and out[-1] else (text[m_start - 1] if m_start > 0 else "")
            prefix = " " if prev and prev not in _NO_LEAD_SPACE else ""
            out.append(prefix + ", ".join(f"[{label}]({href})" for label, href in links))
        else:
            out.append(match.group(0))
        pos = match.end()
    out.append(segment[pos:])
    return "".join(out)


def resolve_inline_citations(text: str, annotations) -> str:
    """Replace PUA cite markers aligned with valid ``annotations`` by Markdown links."""
    if not isinstance(text, str) or START not in text:
        return text
    parsed = _collect_indexed_annotations(annotations, len(text))
    if not parsed:
        return text
    claimed: set[int] = set()
    return "".join(
        text[s:e] if is_code or START not in text[s:e] else _resolve_segment(text, s, e, parsed, claimed)
        for s, e, is_code in _iter_prose_spans(text)
    )


def _entity_label(body: str) -> str | None:
    first = body.split(SEP, 1)[0]
    try:
        data = json.loads(first)
    except ValueError:
        return None
    if isinstance(data, list) and len(data) >= 2 and isinstance(data[1], str) and data[1].strip():
        return data[1]
    return None


def _replace_token(raw: str) -> tuple[str, bool]:
    """Return (replacement, stripped). Unknown or malformed directives stay intact."""
    match = _TOKEN.fullmatch(raw)
    if not match:
        return raw, False
    kind = match["kind"]
    if kind in STRIP_DIRECTIVES:
        return "", True
    if kind == "entity":
        label = _entity_label(match["body"])
        return (label, False) if label is not None else (raw, False)
    return raw, False


def _drop_trailing_space(out: list[str], next_char: str) -> None:
    if next_char and next_char not in _AFTER_STRIP:
        return
    while out and not out[-1]:
        out.pop()
    tail = "".join(out[-2:])[-2:]
    if len(tail) == 2 and tail[1] == " " and not tail[0].isspace():
        if out and out[-1].endswith(" "):
            out[-1] = out[-1][:-1]


def _sanitize_prose(segment: str) -> str:
    out: list[str] = []
    pos = 0
    for match in _TOKEN.finditer(segment):
        out.append(segment[pos:match.start()])
        replacement, stripped = _replace_token(match.group(0))
        if stripped:
            next_char = segment[match.end()] if match.end() < len(segment) else ""
            _drop_trailing_space(out, next_char)
        else:
            out.append(replacement)
        pos = match.end()
    out.append(segment[pos:])
    return "".join(out)


def sanitize_inline_markup(text: str) -> str:
    """Degrade unaligned OpenAI PUA inline markup outside Markdown code spans."""
    if not isinstance(text, str) or START not in text:
        return text
    parts = []
    for start, end, is_code in _iter_prose_spans(text):
        segment = text[start:end]
        parts.append(segment if is_code or START not in segment else _sanitize_prose(segment))
    return "".join(parts)


def sanitize_for_replay(text: str) -> str:
    """Sanitize outbound assistant history without turning a reply empty."""
    if not isinstance(text, str) or START not in text:
        return text
    cleaned = sanitize_inline_markup(text)
    return cleaned if cleaned.strip() else text


class StreamMarkupFilter:
    """Incrementally filter unaligned PUA inline markup across streaming chunks."""

    def __init__(self):
        self._token = ""
        self._tick_run = 0
        self._fence: str | None = None
        self._inline_ticks = 0
        self._line = ""
        self._prev_char = ""
        self._prev_prev_char = ""
        self._skip_space = False

    def feed(self, text: str, *, final: bool = False) -> str:
        out: list[str] = []
        for char in text:
            self._step(char, out)
        if final:
            self._commit_ticks()
            if self._token:
                self._emit(self._token, out)
                self._token = ""
        return "".join(out)

    def _in_code(self) -> bool:
        return self._fence is not None or self._inline_ticks > 0

    def _emit(self, piece: str, out: list[str]) -> None:
        if not piece:
            return
        if self._skip_space:
            self._skip_space = False
            if piece[0] == " ":
                piece = piece[1:]
                if not piece:
                    return
        out.append(piece)
        if len(piece) >= 2:
            self._prev_prev_char, self._prev_char = piece[-2], piece[-1]
        else:
            self._prev_prev_char, self._prev_char = self._prev_char, piece[-1]

    def _update_line(self, char: str) -> None:
        if char == "\n":
            match = _FENCE.fullmatch(self._line.rstrip("\r"))
            if self._fence is not None:
                if match and match[1][0] == self._fence[0] and len(match[1]) >= len(self._fence) and not match[2].strip():
                    self._fence = None
            elif match and (match[1][0] == "~" or "`" not in match[2]):
                self._fence = match[1]
            self._line = ""
            self._inline_ticks = 0
        elif len(self._line) < 128:
            self._line += char

    def _commit_ticks(self) -> None:
        if not self._tick_run:
            return
        run, self._tick_run = self._tick_run, 0
        if self._fence is None:
            if self._inline_ticks == 0:
                self._inline_ticks = run
            elif run == self._inline_ticks:
                self._inline_ticks = 0

    def _step_token(self, char: str, out: list[str]) -> None:
        if char == START:
            for c in self._token:
                self._update_line(c)
            self._emit(self._token, out)
            self._token = START
            return
        self._token += char
        if char == END:
            replacement, stripped = _replace_token(self._token)
            self._token = ""
            if stripped:
                self._skip_space = self._prev_char == " " and bool(self._prev_prev_char) and not self._prev_prev_char.isspace()
            else:
                self._emit(replacement, out)
        elif len(self._token) >= MAX_STREAM_HOLD:
            for c in self._token:
                self._update_line(c)
            self._emit(self._token, out)
            self._token = ""

    def _step(self, char: str, out: list[str]) -> None:
        if self._token:
            self._step_token(char, out)
            return
        if char == "`" and self._fence is None:
            self._tick_run += 1
            self._emit(char, out)
            self._update_line(char)
            return
        self._commit_ticks()
        if char == START and not self._in_code():
            self._token = START
            return
        self._emit(char, out)
        self._update_line(char)


class AssistantStreamFilter:
    """Redact secrets across chunks, then filter PUA inline markup."""

    def __init__(self, redact):
        self._redactor = StreamRedactor(redact)
        self._markup = StreamMarkupFilter()

    def feed(self, text: str, *, final: bool = False) -> str:
        return self._markup.feed(self._redactor.feed(text, final=final), final=final)
