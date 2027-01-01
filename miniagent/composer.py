"""Enhanced composer state: large paste placeholders, visual-line jumps, selection copy, and pending preview."""

from bisect import bisect_left
import math
import threading
from time import monotonic

from .input import grapheme_boundaries
from .presentation import _clip


def append_followups(ui, append, jobs, manager):
    if hasattr(type(ui), 'take_ready_pending_inputs'):
        pending = ui.take_ready_pending_inputs()
    else:
        pending = ui.take_pending_inputs() if hasattr(ui, 'take_pending_inputs') else []
    if jobs:
        pending = [p for p in pending if isinstance(p, MediaPrompt) or p.strip() != '继续']
    for prompt in pending:
        append(prompt)
    if getattr(manager, 'followup_interrupted_wait', False) is True:
        manager.followup_interrupted_wait = False
        if pending:
            ui.notice('追加输入已加入本轮，已停止等待，未取消后台任务。')
    return bool(pending)


def _display_width(char):
    try:
        from prompt_toolkit.utils import get_cwidth
        return max(0, get_cwidth(char))
    except ImportError:
        return 1

LARGE_PASTE_THRESHOLD = 1000
FOLLOWUP_DELAY_SECONDS = 3.0


class PasteStore:
    """Track Codex-style `[Pasted Content N chars]` placeholders for one composer buffer."""

    def __init__(self, threshold=LARGE_PASTE_THRESHOLD):
        self.threshold = threshold
        self.entries = {}

    def clear(self):
        self.entries.clear()

    def prune(self, text):
        stale = [key for key in self.entries if key not in text]
        for key in stale:
            del self.entries[key]

    def snapshot(self, text):
        self.prune(text)
        return {key: value for key, value in self.entries.items() if key in text}

    def restore(self, entries):
        self.entries = dict(entries or {})

    def _next_placeholder(self, count):
        base = f"[Pasted Content {count} chars]"
        prefix = base + " #"
        max_suffix = 0
        for key in self.entries:
            if key == base:
                max_suffix = max(max_suffix, 1)
            elif key.startswith(prefix) and key[len(prefix):].isdecimal():
                max_suffix = max(max_suffix, int(key[len(prefix):]))
        return base if max_suffix == 0 else f"{base} #{max_suffix + 1}"

    def insert(self, text, *, collapse=True):
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if not collapse or len(normalized) <= self.threshold:
            return normalized
        placeholder = self._next_placeholder(len(normalized))
        self.entries[placeholder] = normalized
        return placeholder

    def spans(self, text):
        if not self.entries or not text:
            return []
        keys = sorted(self.entries, key=len, reverse=True)
        found = []
        index = 0
        length = len(text)
        while index < length:
            matched = None
            if text[index] == "[":
                for key in keys:
                    if text.startswith(key, index):
                        matched = key
                        break
            if matched is not None:
                found.append((index, index + len(matched)))
                index += len(matched)
            else:
                index += 1
        return found

    def span_at(self, text, cursor, direction=0):
        for start, end in self.spans(text):
            if start < cursor < end:
                return start, end
            if direction < 0 and cursor == end:
                return start, end
            if direction > 0 and cursor == start:
                return start, end
        return None

    def expand(self, text):
        spans = self.spans(text)
        if not spans:
            return text
        parts = []
        cursor = 0
        for start, end in spans:
            parts.append(text[cursor:start])
            parts.append(self.entries[text[start:end]])
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)


def paste_highlight_processor(store):
    """Build a prompt_toolkit Processor that styles active large-paste placeholders."""
    from prompt_toolkit.layout.processors import Processor, Transformation

    class PasteHighlightProcessor(Processor):
        def apply_transformation(self, ti):
            if not store.entries:
                return Transformation(ti.fragments)
            line = "".join(text for _, text in ti.fragments)
            spans = store.spans(line)
            if not spans:
                return Transformation(ti.fragments)
            result, offset, span_index = [], 0, 0
            for style, text in ti.fragments:
                cursor = 0
                while cursor < len(text):
                    pos = offset + cursor
                    while span_index < len(spans) and spans[span_index][1] <= pos:
                        span_index += 1
                    if span_index >= len(spans):
                        result.append((style, text[cursor:]))
                        break
                    start, end = spans[span_index]
                    if pos < start:
                        cut = min(len(text), cursor + (start - pos))
                        result.append((style, text[cursor:cut]))
                    else:
                        cut = min(len(text), cursor + (end - pos))
                        result.append(("class:input.paste", text[cursor:cut]))
                    cursor = cut
                offset += len(text)
            return Transformation(result)

    return PasteHighlightProcessor()


def _char_cells(char, column, tab_width=4):
    if char == "\t":
        return tab_width - column % tab_width
    return _display_width(char)


def visual_lines(text, width, first_prefix=3, tab_width=4):
    """Return `(start, end, prefix_cols)` for each wrapped visual line in `text`."""
    width = max(1, width)
    lines = []
    start = 0
    col = first_prefix
    prefix = first_prefix
    tab_col = 0
    for index, char in enumerate(text):
        if char == "\n":
            lines.append((start, index, prefix))
            start = index + 1
            col = 0
            prefix = 0
            tab_col = 0
            continue
        cells = _char_cells(char, tab_col, tab_width)
        if col > prefix and col + cells > width:
            lines.append((start, index, prefix))
            start = index
            col = 0
            prefix = 0
        col += cells
        tab_col += cells
    lines.append((start, len(text), prefix))
    return lines


def _line_display_col(text, line_start, target, prefix, tab_width=4):
    col = prefix
    tab_col = 0
    for index in range(line_start, target):
        cells = _char_cells(text[index], tab_col, tab_width)
        col += cells
        tab_col += cells
    return col


def _index_for_display_col(text, start, end, prefix, target_col, spans=(), tab_width=4):
    points = grapheme_boundaries(text[start:end])
    best = start
    col = prefix
    tab_col = 0
    for left, right in zip(points, points[1:]):
        if col >= target_col:
            break
        segment = text[start + left:start + right]
        seg_cells = 0
        for char in segment:
            cells = _char_cells(char, tab_col, tab_width)
            seg_cells += cells
            tab_col += cells
        if col + seg_cells > target_col and target_col - col < (col + seg_cells) - target_col:
            break
        col += seg_cells
        best = start + right
    for span_start, span_end in spans:
        if span_start < best < span_end:
            return span_start if best - span_start <= span_end - best else span_end
    return best


def _visual_row_of(lines, cursor, text):
    for row, (start, end, _) in enumerate(lines):
        is_last = row == len(lines) - 1
        if cursor < end or (cursor == end and (is_last or (end < len(text) and text[end] == "\n"))):
            return row
    return len(lines) - 1


def move_visual_vertical(text, cursor, direction, width, *, first_prefix=3, preferred_col=None, spans=()):
    """Move cursor one wrapped line up/down; jump to start/end at edges like Codex.

    Returns `(new_cursor, next_preferred_col)`, with None at a motion boundary.
    """
    if not text:
        return None, None
    lines = visual_lines(text, width, first_prefix=first_prefix)
    row = _visual_row_of(lines, cursor, text)
    start, _, prefix = lines[row]
    col = _line_display_col(text, start, cursor, prefix)
    target_col = col if preferred_col is None else preferred_col
    target_row = row + (-1 if direction < 0 else 1)
    if target_row < 0:
        return (0, None) if cursor > 0 else (None, None)
    if target_row >= len(lines):
        return (len(text), None) if cursor < len(text) else (None, None)
    next_start, next_end, next_prefix = lines[target_row]
    # Avoid landing on the wrap boundary that belongs visually to the following row.
    if target_row + 1 < len(lines) and next_end == lines[target_row + 1][0] and next_end > next_start:
        points = grapheme_boundaries(text[next_start:next_end])
        next_end = next_start + points[max(0, bisect_left(points, next_end - next_start) - 1)]
    moved = _index_for_display_col(text, next_start, next_end, next_prefix, target_col, spans=spans)
    return moved, target_col


def composer_selected_text(buffer, *, secret=False, pastes=None):
    """Return selected text in the composer without mutating the buffer."""
    if secret or buffer.selection_state is None:
        return ""
    _, clipboard = buffer.document.cut_selection()
    text = clipboard.text
    if not text:
        return ""
    return pastes.expand(text) if pastes is not None else text


def handle_composer_selection_key(event, buffer, *, secret=False, pastes=None):
    """Copy or clear composer selection on Ctrl+C / Esc. Returns True if handled."""
    if buffer.selection_state is None:
        return False
    if event.key_sequence[-1].key == "c-c":
        text = composer_selected_text(buffer, secret=secret, pastes=pastes)
        if text:
            from .clipboard import copy_text
            event.app.clipboard.set_text(text)
            copy_text(text, event.app.output)
    buffer.exit_selection()
    return True


def selection_footer(transcript_selected, buffer, *, secret=False, pastes=None):
    """Return toolbar selection hint for transcript or composer selection, or None."""
    if transcript_selected:
        return f" 已选中 {len(transcript_selected)} 字符 · Ctrl+C 复制并取消选择 · Esc 取消选择 · PgUp/PgDn 跨页"
    selected = composer_selected_text(buffer, secret=secret, pastes=pastes)
    if selected:
        return f" 输入框已选中 {len(selected)} 字符 · Ctrl+C 复制并取消选择 · Esc 取消选择"
    return None


class MediaPrompt(str):
    """A single queued local prompt owns its attachments until consumed or withdrawn."""

    def __new__(cls, text, attachments):
        value = super().__new__(cls, text)
        value.attachments = tuple(attachments)
        return value


class PendingQueue:
    """Manage queued follow-up inputs with a withdrawal grace delay."""

    def __init__(self, lock, items_getter, items_setter, on_change, delay=FOLLOWUP_DELAY_SECONDS):
        self._lock = lock
        self._get = items_getter
        self._set = items_setter
        self._changed = on_change
        self._condition = threading.Condition(lock)
        self._meta = []
        self.media = []
        self.delay = delay
        self.waiting = False

    def _sync(self):
        items = self._get()
        if len(self._meta) > len(items):
            del self._meta[len(items):]
        while len(self._meta) < len(items):
            text = items[len(self._meta)]
            self._meta.append({"ready_at": 0.0, "display": text, "pastes": {}})
        return items

    def wake(self):
        with self._lock:
            self._condition.notify_all()

    def pending_media(self):
        with self._lock:
            return [*self.media, *(d for p in self._get() if isinstance(p, MediaPrompt) for d in p.attachments)]

    def media_count(self):
        return len(self.pending_media())

    def enqueue_local(self, text, **options):
        with self._lock:
            if self.media:
                text = MediaPrompt(text, self.media)
                self.media.clear()
            self.enqueue(text, **options)

    def enqueue(self, text, *, display=None, pastes=None, delay=None):
        wait = self.delay if delay is None else delay
        with self._lock:
            items = self._sync()
            items.append(text)
            ready_at = monotonic() + max(0.0, wait) if wait > 0 else 0.0
            self._meta.append({"ready_at": ready_at, "display": display or text, "pastes": dict(pastes or {})})
            self._condition.notify_all()
            self._changed()

    def entries(self):
        with self._lock:
            items = self._sync()
            return list(zip(items, list(self._meta)))

    def remaining(self):
        with self._lock:
            items = self._sync()
            if not items:
                return 0.0
            deadline = max((row["ready_at"] for row in self._meta), default=0.0)
            return max(0.0, deadline - monotonic())

    def has_ready(self):
        with self._lock:
            items = self._sync()
            if not items:
                return False
            deadline = max((row["ready_at"] for row in self._meta), default=0.0)
            return monotonic() >= deadline

    def pop_first(self):
        with self._lock:
            items = self._sync()
            self._meta.pop(0)
            value = items.pop(0)
            self._condition.notify_all()
            self._changed()
            return value

    def confirm(self):
        """Seal only the current batch. Later submissions get a fresh grace period."""
        with self._lock:
            if not self._sync() or self._meta[-1].get("confirmed"):
                return False
            for entry in self._meta:
                entry.update(ready_at=0.0, confirmed=True)
            self._condition.notify_all()
            self._changed()
            return True

    def editable(self):
        with self._lock:
            return not self.media and bool(self._sync()) and not self._meta[-1].get("confirmed")

    def withdraw(self, buffer, pastes=None):
        with self._lock:
            items = self._sync()
            if self.media or not items or self._meta[-1].get("confirmed"):
                return False
            text = items.pop()
            if isinstance(text, MediaPrompt):
                self.media.extend(text.attachments)
                text = str(text)
            meta = self._meta.pop()
            if pastes is not None and meta["pastes"]:
                pastes.restore(meta["pastes"])
                buffer.insert_text(meta["display"])
            else:
                buffer.insert_text(text)
            self._condition.notify_all()
            self._changed()
            return True

    def take_now(self):
        with self._lock:
            items = list(self._get())
            self._set([])
            self._meta.clear()
            self._condition.notify_all()
            self._changed()
            return items

    def take_ready(self, check_cancelled, *, consume=True):
        with self._lock:
            try:
                while self._get():
                    check_cancelled()
                    left = self.remaining()
                    if left <= 0:
                        return self.take_now() if consume else []
                    self.waiting = True
                    self._condition.wait(min(left, 0.05))
                return []
            finally:
                if self.waiting:
                    self.waiting = False
                    self._changed()


def pending_preview_fragments(terminal, width):
    """Render queued follow-up inputs above the composer, Codex-style."""
    entries = terminal._pending_queue.entries()
    if not entries:
        return []
    width = max(20, width)
    remaining = terminal._pending_queue.remaining()
    if remaining > 0:
        seconds = f"{math.ceil(remaining * 10) / 10:.1f}s"
        header = f" ⏳ 等待发送 · 撤回缓冲 {seconds} · 空输入 Enter 立即发送 · Shift+← 撤回\n"
    elif entries[-1][1].get("confirmed"):
        header = f" • 已确认发送 {len(entries)} 条 · 等待当前轮次结束\n"
    else:
        header = " ⏳ 等待发送 · 已预留下一次请求 · Shift+← 撤回\n"
    fragments = [("class:pending.title", _clip(header[:-1], width) + "\n")]
    max_lines = 4
    shown = 0
    for index, (text, meta) in enumerate(entries):
        display = meta.get("display") or text
        if isinstance(text, MediaPrompt):
            display = f'[附件 ×{len(text.attachments)}] {display}'
        lines = display.splitlines() or [""]
        for line_index, line in enumerate(lines[:2]):
            if shown >= max_lines:
                remaining_count = len(entries) - index
                fragments.append(("class:notice", f"    … 还有 {remaining_count} 条待发送\n"))
                return fragments
            prefix = "  ↳ " if line_index == 0 else "    "
            suffix = " …" if line_index == 1 and len(lines) > 2 else ""
            fragments.append(("class:pending", prefix + _clip(line, max(8, width - 6 - len(suffix))) + suffix + "\n"))
            shown += 1
    return fragments


def register_composer_bindings(bindings, pastes, *, get_width, get_prefix_width, reading, secret, has_menu):
    """Register bracketed paste collapsing and Codex-style wrapped Up/Down navigation."""
    from prompt_toolkit.keys import Keys
    vertical_state = {"preferred_col": None, "cursor": None, "text": None}
    recalled = None

    @bindings.add(Keys.BracketedPaste)
    def bracketed_paste(event):
        buffer = event.current_buffer
        if buffer.selection_state is not None:
            buffer.cut_selection()
        # Some consoles wrap an IME commit (including punctuation) as a paste.
        # Insert short single-line text literally. Never replay it as key bindings.
        text = event.data
        if len(text) > pastes.threshold or '\r' in text or '\n' in text:
            text = pastes.insert(text, collapse=bool(reading() and not secret()))
        buffer.insert_text(text)
        pastes.prune(buffer.text)
        vertical_state["preferred_col"] = None

    @bindings.add("up", filter=~has_menu)
    @bindings.add("down", filter=~has_menu)
    def vertical_jump(event):
        nonlocal recalled
        buffer = event.current_buffer
        if buffer.selection_state is not None:
            buffer.exit_selection()
        direction = -1 if event.key_sequence[-1].key == "up" else 1
        width = get_width()
        prefix = get_prefix_width()
        if reading() and (not buffer.text or recalled == (buffer.working_index, buffer.document)):
            vertical_state.update(preferred_col=None, cursor=None, text=None)
            (buffer.history_backward if direction < 0 else buffer.history_forward)()
            recalled = (buffer.working_index, buffer.document)
            pastes.prune(buffer.text)
            return
        recalled = None
        same_chain = (vertical_state["cursor"] == buffer.cursor_position
                      and vertical_state["text"] == buffer.text)
        preferred = vertical_state["preferred_col"] if same_chain else None
        moved, next_col = move_visual_vertical(
            buffer.text, buffer.cursor_position, direction, width,
            first_prefix=prefix, preferred_col=preferred, spans=pastes.spans(buffer.text),
        )
        if moved is None:
            vertical_state.update(preferred_col=None, cursor=None, text=None)
            return
        buffer.cursor_position = moved
        vertical_state.update(preferred_col=next_col, cursor=moved, text=buffer.text)
