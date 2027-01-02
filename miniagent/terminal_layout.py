"""Map transcript fragments to selectable rows and clickable headings."""
from bisect import bisect_right
from heapq import merge
from itertools import accumulate
from typing import NamedTuple

from prompt_toolkit.application import get_app
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.containers import ConditionalContainer, Float, FloatContainer, HSplit
from prompt_toolkit.formatted_text import split_lines
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import Processor, Transformation
from prompt_toolkit.layout.screen import Char, WritePosition
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from prompt_toolkit.utils import get_cwidth

from . import __version__, goals
from .activity import byte_count


class FrameState:
    """Freeze cross-thread UI flags across one prompt_toolkit render pass.

    Worker threads toggle activity/menu/live_card concurrently with rendering.
    Snapshotting them in before_render keeps layout filters consistent between
    preferred_height() and write_to_screen(), preventing mid-frame HSplit
    height-budget mismatches (red 'Window too small...') and partial UI tears.
    """

    def __init__(self, terminal, task_menu, get_activity):
        self.terminal = terminal
        self.task_menu = task_menu
        self.get_activity = get_activity
        self._snapshot = None

    def capture(self):
        with self.terminal._lock:
            request = self.task_menu.request()
            header = self.terminal._header is not None
            self._snapshot = {
                'activity': self.get_activity(self.terminal),
                'has_pending': self.terminal.has_pending_inputs(),
                'live_card': getattr(self.terminal, 'live_card', None),
                'menu_request': request,
                'has_header': header,
                'show_welcome': header and self.terminal.show_welcome(),
            }

    def release(self):
        self._snapshot = None

    def bind(self, app, before_capture=None):
        def before(_):
            if before_capture is not None:
                before_capture()
            self.capture()
        app.before_render += before
        app.after_render += lambda _: self.release()

    def activity(self):
        return self._snapshot['activity'] if self._snapshot is not None else self.get_activity(self.terminal)

    def has_pending(self):
        return self._snapshot['has_pending'] if self._snapshot is not None else self.terminal.has_pending_inputs()

    def live_card(self):
        if self._snapshot is not None:
            return self._snapshot['live_card']
        return getattr(self.terminal, 'live_card', None)

    def menu_request(self):
        return self._snapshot['menu_request'] if self._snapshot is not None else self.task_menu.request()

    def choosing(self):
        return self.menu_request() is not None

    def has_header(self):
        return self._snapshot['has_header'] if self._snapshot is not None else self.terminal._header is not None

    def show_welcome(self):
        if self._snapshot is not None:
            return self._snapshot['show_welcome']
        return self.terminal._header is not None and self.terminal.show_welcome()


def _hide_with_card(pane, show):
    # Merge ~has_card into each child's ConditionalContainer instead of wrapping
    # composer_pane in a nested HSplit: a nested HSplit recalculates
    # _divide_heights() inside a fixed parent budget and falls back to red
    # 'Window too small...' if an optional row (e.g. activity progress) appears
    # between outer layout and inner draw.
    if isinstance(pane, ConditionalContainer) and pane.alternative_content is None:
        return ConditionalContainer(pane.content, filter=pane.filter & show)
    return ConditionalContainer(pane, filter=show)


def root_layout(terminal, body, composer_pane, menu_pane, footer, get_columns, *, frame=None):
    get_card = frame.live_card if frame is not None else lambda: getattr(terminal, 'live_card', None)
    has_card = Condition(lambda: get_card() is not None)
    has_header = Condition(frame.has_header if frame is not None else lambda: terminal._header is not None)
    show_welcome = Condition(
        frame.show_welcome if frame is not None else lambda: terminal._header is not None and terminal.show_welcome()
    )

    def card_fragments():
        card = get_card()
        if card is None:
            return []
        try:
            size = get_app().output.get_size()
            columns, rows = size.columns, size.rows
        except Exception:
            columns, rows = get_columns(), 24
        return card.fragments(columns, rows)

    card_pane = ConditionalContainer(
        Window(FormattedTextControl(card_fragments), dont_extend_height=True, wrap_lines=False),
        filter=has_card,
    )
    return FloatContainer(HSplit([
        ConditionalContainer(Window(FormattedTextControl(f'MiniAgent {__version__}'),
                                    height=1, style='class:heading'),
                             filter=show_welcome),
        body,
        menu_pane,
        card_pane,
        *(_hide_with_card(pane, ~has_card) for pane in composer_pane),
        ConditionalContainer(Window(FormattedTextControl(lambda: terminal.session_status(get_columns())),
                                    height=1, style='class:pending'),
                             filter=has_header),
        Window(FormattedTextControl(lambda: terminal.statistics(columns=get_columns())), dont_extend_height=True,
               wrap_lines=True, style='class:stats'),
        Window(FormattedTextControl(footer), height=1, style='class:toolbar'),
    ]), floats=[Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=9))])


def _fit_line(text, budget):
    if budget <= 0:
        return ''
    used = 0
    cut = None
    for i, char in enumerate(text):
        used += get_cwidth(char)
        if used >= budget and cut is None:
            cut = i
        if used > budget:
            return text[:cut] + '…'
    return text


def short_tokens(value):
    if value < 1000:
        return str(value)
    # Promote at the rounding boundary rather than displaying 1000K.
    scale, unit = (1_000_000, 'M') if value >= 999_950 else (1000, 'K')
    decimals = 2 if value < 10 * scale else 1
    return f'{value / scale:.{decimals}f}'.rstrip('0').rstrip('.') + unit


def usage_line(totals, columns):
    """Keep the token total visible before optional breakdowns and traffic."""
    def count(*keys):
        value = short_tokens(sum(totals.get(key, 0) for key in keys))
        return value + '+未知' if any(totals.get(key + '_missing') for key in keys) else value

    label = '恢复后累计' if totals.get('partial_history') else '累计'
    total = f"{label} {count('prompt', 'completion')} tokens"
    inputs, outputs = count('prompt'), count('completion')
    summary = f'{total} · 输入 {inputs} · 输出 {outputs}'
    detail = f"{summary} · 缓存 {count('cached')} · 推理 {count('reasoning')}"
    traffic = ''
    if 'sent_bytes' in totals:
        traffic = ' · 流量 ' + byte_count(totals['sent_bytes'] + totals.get('received_bytes', 0))
    for line in (detail + traffic, detail, summary + traffic, summary, total):
        if get_cwidth(line) <= columns:
            return line
    return _fit_line(total.removesuffix(' tokens'), columns)


def session_line(columns, fields, saving, heartbeat, unread):
    """Share spare cells between variable fields, reserving permission visibility."""
    model, directory, title, approval = fields
    compact = columns < 74
    sep = ' · ' if not compact else ' '
    suffix = approval if compact else f'权限: {approval} · 保存: {saving}'
    if heartbeat:
        suffix += sep + (heartbeat[-1:] if compact else heartbeat)
    if unread:
        suffix += sep + unread
    available = columns - get_cwidth(suffix) - 3 * len(sep)
    if available < 6:
        return [('class:heading', _fit_line(suffix, columns))]
    if len(title) > 20:
        title = title[:19] + '…'
    fields = [model, directory, title]
    widths = [get_cwidth(field) for field in fields]
    for n, i in enumerate(sorted(range(3), key=widths.__getitem__)):
        widths[i] = min(widths[i], available // (3 - n))
        available -= widths[i]
    return [('class:heading', _fit_line(model, widths[0])), ('', sep),
            ('class:path', _fit_line(directory, widths[1])), ('', sep),
            ('class:session-title', _fit_line(title, widths[2])), ('', sep + suffix)]


class FoldRow(NamedTuple):
    event: object
    heading: int
    clickable: bool


def fold_rows(fragments, targets, user_headings=None):
    """Map logical rows, including multi-line fragments and the user band margin."""
    result = {}
    headings = {}
    row = end = 0
    for index, (style, text) in enumerate(fragments):
        if style == 'class:user' and text.startswith('› '):
            row += 1
            if user_headings is not None:
                # The final row is either padding or the inline token count.
                body = text[2:].rsplit('\n', 2)[0]
                user_headings.append((row, ' '.join(body.split())))
        if index in targets:
            event, size = targets[index]
            heading, end = headings.setdefault(id(event), row), index + size
        count = text.count('\n')
        if index < end:
            for y, line in enumerate(text.split('\n'), row):
                if line or (event.expanded and y < row + count):
                    clickable = (y < heading + getattr(event, 'summary_rows', 1)
                                 or style == 'class:fold' or not event.expanded)
                    result[y] = FoldRow(event, heading, clickable)
        row += count
    return result


def pinned_user(headings, row, col):
    """Find the turn at the viewport edge, including its leading margin."""
    index = bisect_right(headings, row + 1, key=lambda item: item[0]) - 1
    if index >= 0:
        heading, preview = headings[index]
        if heading < row or (heading == row and col):
            return heading, preview
    return None


def draw_transcript_bar(screen, handlers, position, user, title):
    """Share one overlay row so paging with one line of overlap skips no text."""
    area = WritePosition(position.xpos, position.ypos, position.width, 1)
    parts = []
    if title is not None:
        label = '  ▴ 收起 ' if user else '  ▴ 收起 · ' + title.removeprefix('• ')
        parts.append(('class:fold reverse', label))
    split = get_cwidth(parts[0][1]) if parts else 0
    if user:
        parts.append(('class:user bold', _fit_line(' ↑ › ' + user[1], position.width - split)))
    style = 'class:user' if user else 'class:fold reverse'
    bar = Window(FormattedTextControl(parts), style=style, always_hide_cursor=True)
    bar.write_to_screen(screen, handlers, area, '', True, 0)
    return split if user else position.width


def _reuse_transcript_lines(previous, lines, snapshot):
    """Reuse complete rows only up to a matching fragment ending in a newline."""
    start = cut = row = 0
    for index, (old, new) in enumerate(zip(previous, snapshot)):
        if old != new:
            break
        row += new[1].count('\n')
        if new[1].endswith('\n'):
            start, cut = index + 1, row
    if not start:
        return list(split_lines(snapshot))
    # split_lines carries the newline's style into the next row, even at EOF.
    tail = snapshot[start:]
    tail.insert(0, (snapshot[start - 1][0], ''))
    result = lines[:cut]
    result.extend(split_lines(tail))
    return result


class TranscriptLines(UIControl):
    """Measure and paint one snapshot per frame; reuse styled lines across redraws."""

    def __init__(self, terminal, content):
        self.terminal = terminal
        self.content = content
        self.frame = self.source = self.bounds = None

    def _prepare(self, width):
        frame = (get_app().render_counter, width)
        if self.frame == frame:
            return
        snapshot, bounds, self.rows = self.content(max(1, width))
        if self.source is not snapshot or self.bounds != bounds:
            if self.source is not None and self.bounds is None and bounds is None:
                self.lines = _reuse_transcript_lines(self.source, self.lines, snapshot)
            else:
                fragments = highlight_range(snapshot, *bounds) if bounds else snapshot
                self.lines = list(split_lines(fragments))
            self.source, self.bounds = snapshot, bounds
        self.frame = frame

    def preferred_height(self, width, max_available_height, wrap_lines, get_line_prefix):
        self._prepare(width)
        return min(len(self.rows), max_available_height)

    def create_content(self, width, height):
        self._prepare(width)
        index = self.terminal._scroll_line
        last = len(self.rows) - 1
        anchor = self.rows[last if index is None else min(last, max(0, index))]
        return UIContent(get_line=self.lines.__getitem__, line_count=len(self.lines),
                         cursor_position=anchor, show_cursor=False)


class TranscriptActivity:
    """Track changes to the live transcript while its viewport is held."""

    def __init__(self):
        self.observed = None
        self.unseen = False

    def observe(self, fragments, width, held):
        if not held:
            self.unseen = False
        elif self.observed is not None:
            previous, previous_width = self.observed
            if width == previous_width and previous is not fragments:
                self.unseen |= previous != fragments
        self.observed = fragments, width

    def label(self, width):
        status = '有新消息' if self.unseen else '无新消息'
        for label in (f'〔 {status} · ↓ 回到底部 〕', '〔 ↓ 回到底部 〕', '↓'):
            if get_cwidth(label) <= width:
                return label
        return ''


def goal_badge(terminal, width):
    """Right-align in the existing composer margin; never borrow the scroll control's cells."""
    progress = terminal.goal_provider()
    if not progress or width < 1:
        return []
    status, seconds, objective = progress
    state = goals.STATUSES[status]
    label = 'Goal ' + state
    timer = f' · {seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}'
    if get_cwidth(label) > width:
        label = _fit_line(state, width)
    left = width - get_cwidth(label)
    timer = timer if left >= get_cwidth(timer) else ''
    left -= get_cwidth(timer)
    summary = ''
    if left >= 7:
        line = ' '.join(terminal._safe(objective).split())
        text = ''.join(char for char in line if char.isprintable())
        summary = ' · ' + _fit_line(text, min(44, left - 3))
    style = 'class:goal' if status in ('active', 'complete') else 'class:goal.rest'
    return [('', ' ' * (left - get_cwidth(summary))), (style, label),
            ('class:goal.time', timer), ('class:pending', summary)]


def follow_frame(composer, activity, visible, jump, terminal):
    def click(event):
        if event.event_type == MouseEventType.MOUSE_UP and event.button in {MouseButton.LEFT, MouseButton.NONE}:
            jump()
            return None
        return NotImplemented

    def label():
        width = get_app().output.get_size().columns - 2
        text = activity.label(width) if visible() else ''
        parts = [('class:fold reverse', text, click)] if text else []
        room = width - get_cwidth(text)
        if room >= 8:
            parts.extend(goal_badge(terminal, room))
        return parts

    return HSplit([Window(FormattedTextControl(label), height=1), composer,
                   Window(height=1)], style='class:input')


def wrap_transcript(text, width, prefix):
    rows, row_starts, _ = wrap_transcript_incremental(text, width, prefix)
    return rows, row_starts


def wrap_transcript_incremental(text, width, prefix, previous=None):
    lines = text.split('\n')
    rows, row_starts, prefixes = [], [], []
    start = 0
    if previous is not None and previous[0] == width:
        _, prev_lines, prev_rows, prev_starts, prev_prefixes = previous
        limit = min(len(lines), len(prev_lines))
        while start < limit:
            pair = (len(prefix(start, 0)), len(prefix(start, 1)))
            if lines[start] != prev_lines[start] or pair != prev_prefixes[start]:
                break
            start += 1
        if start:
            end_row = prev_starts[start] if start < len(prev_starts) else len(prev_rows)
            rows = prev_rows[:end_row]
            row_starts = prev_starts[:start]
            prefixes = prev_prefixes[:start]
    for y in range(start, len(lines)):
        line = lines[y]
        first, cont = len(prefix(y, 0)), len(prefix(y, 1))
        prefixes.append((first, cont))
        row_starts.append(len(rows))
        rows.append(Point(0, y))
        used = first
        for x, char in enumerate(line):
            cells = get_cwidth(Char.display_mappings.get(char, char))
            if used and used + cells > width:
                rows.append(Point(x, y))
                used = cont
            used += cells
    return rows, row_starts, (width, lines, rows, row_starts, prefixes)


class TranscriptSelection:
    """Bind pointer coordinates and copy offsets to the same frozen transcript."""

    def __init__(self):
        self.state = dict(text='', tabs=[], decorations=[])
        self._wrap = None
        self.lines = ['']
        self._offsets = None
        self.clear()

    def clear(self):
        self.state.update(start=None, end=None, dragging=False, edge=0, target=None)
        self.state.pop('bar', None)

    def held(self):
        return self.state['dragging'] or self.state['start'] != self.state['end']

    def copy(self):
        state = self.state
        if state['start'] is None or state['end'] is None:
            return ''
        start, end = sorted((state['start'], state['end']))
        return _copy_transcript_range(state['text'], state['tabs'], start, end, state['decorations'])

    def wrap(self, text, width, prefix):
        rows, starts, self._wrap = wrap_transcript_incremental(text, width, prefix, self._wrap)
        self.state['text'] = text
        self.lines = self._wrap[1]
        self._offsets = None
        return rows, starts

    def offset(self, point):
        # Most frames have no selection. Index once on first use; y accounts for newlines.
        if self._offsets is None:
            self._offsets = list(accumulate(map(len, self.lines), initial=0))
        y = min(max(0, point.y), len(self.lines) - 1)
        return self._offsets[y] + y + min(max(0, point.x), len(self.lines[y]))


def highlight_range(fragments, start, end):
    highlighted, index = [], 0
    for style, text in fragments:
        left = max(0, min(len(text), start - index))
        right = max(left, min(len(text), end - index))
        highlighted.extend([(style, text[:left]),
                            (style + ' reverse', text[left:right]),
                            (style, text[right:])])
        index += len(text)
    return highlighted


def _expand_transcript_tabs(fragments, tab_width=4):
    """Expand tabs across style boundaries and remember their display ranges."""
    if not any('\t' in text for _, text in fragments):
        return fragments, []
    expanded, tabs, pending = [], [], []
    column = offset = 0
    for style, text in fragments:
        if style == 'class:user' and text.startswith('› '):
            pending.clear()
            column = -get_cwidth('› ')
        elif style in {'class:diff.add', 'class:diff.remove'} and text.startswith(('    +', '    -')):
            pending.clear()
            column = -1  # The diff marker is outside the source text.
        parts = text.split('\t')
        for index, part in enumerate(parts):
            # Measure only when a tab actually needs the current column.
            if '\n' in part:
                pending.clear()
                column = 0
            pending.append(part.rpartition('\n')[2])
            offset += len(part)
            if index + 1 < len(parts):
                column += sum(get_cwidth(Char.display_mappings.get(c, c)) for s in pending for c in s)
                pending.clear()
                count = tab_width - column % tab_width
                tabs.append((offset, offset + count))
                parts[index] += ' ' * count
                column += count
                offset += count
        expanded.append((style, ''.join(parts)))
    return expanded, tabs


class InputTabs(Processor):
    def apply_transformation(self, ti):
        if not any('\t' in text for _, text in ti.fragments):
            return Transformation(ti.fragments)
        expanded, tabs = _expand_transcript_tabs(ti.fragments)
        positions = [0]
        stops = dict(tabs)
        for _, text in ti.fragments:
            for _ in text:
                pos = positions[-1]
                positions.append(stops.get(pos, pos + 1))
        return Transformation(expanded, lambda i: positions[min(i, len(positions) - 1)],
                              lambda i: bisect_right(positions, i) - 1)


def _transcript_layout(fragments):
    """Decorate only the viewport. Prefixes and row fills never enter selection text."""
    rows, indented, decorations = set(), set(), []
    padded = []
    row = offset = 0
    for style, text in fragments:
        if style == 'class:user' and text.startswith('› '):
            padded.append(('class:margin', '\n'))
        padded.append((style, text))
    snapshot, tabs = _expand_transcript_tabs(padded)
    for style, text in snapshot:
        count = text.count('\n')
        if style == 'class:user' and text.startswith('› '):
            rows.update(range(row - 1, row + count))
            indented.update(range(row + 1, row + count - 1))
        if style == 'class:thought' and text.startswith('  │ '):
            decorations.append((offset, offset + 4))
        if style in {'class:divider', 'class:margin'}:
            decorations.append((offset, offset + len(text)))
        row += count
        offset += len(text)
    return snapshot, tabs, decorations, rows, indented


def _copy_transcript_range(text, tabs, start, end, decorations=()):
    parts = []
    for left, right, replacement in merge(
            ((a, b, '') for a, b in decorations), ((a, b, '\t') for a, b in tabs)):
        if left >= end:
            break
        if right <= start or (replacement and (left < start or right > end)):
            continue
        parts.extend([text[start:max(left, start)], replacement])
        start = min(right, end)
    parts.append(text[start:end])
    return ''.join(parts)
