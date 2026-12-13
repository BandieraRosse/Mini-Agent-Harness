"""Map transcript fragments to selectable rows and clickable headings."""
from bisect import bisect_right
from heapq import merge
from typing import NamedTuple

from prompt_toolkit.layout import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.processors import Processor, Transformation
from prompt_toolkit.layout.screen import Char, WritePosition
from prompt_toolkit.utils import get_cwidth


class FoldRow(NamedTuple):
    event: object
    heading: int
    clickable: bool


def fold_rows(fragments, targets):
    """Map logical rows, including multi-line fragments and the user band margin."""
    result = {}
    headings = {}
    row = end = 0
    for index, (style, text) in enumerate(fragments):
        if style == 'class:user' and text.startswith('› '):
            row += 1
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


def draw_collapse_bar(screen, handlers, position, title):
    """Draw one viewport-only line, keeping it out of selection and scrollback."""
    area = WritePosition(position.xpos, position.ypos, position.width, 1)
    label = '  ▴ 收起 · ' + title.removeprefix('• ')
    bar = Window(FormattedTextControl(label), style='class:fold reverse', always_hide_cursor=True)
    bar.write_to_screen(screen, handlers, area, '', True, 0)


def _expand_transcript_tabs(fragments, tab_width=4):
    """Expand tabs across style boundaries and remember their display ranges."""
    if not any('\t' in text for _, text in fragments):
        return fragments, []
    expanded, tabs = [], []
    column = offset = 0
    for style, text in fragments:
        parts = []
        if style == 'class:user' and text.startswith('› '):
            column = -get_cwidth('› ')
        elif style in {'class:diff.add', 'class:diff.remove'} and text.startswith(('    +', '    -')):
            column = -1  # The diff marker is outside the source text.
        for char in text:
            if char == '\t':
                count = tab_width - column % tab_width
                tabs.append((offset, offset + count))
                char = ' ' * count
            column = 0 if char == '\n' else column + get_cwidth(Char.display_mappings.get(char, char))
            offset += len(char)
            parts.append(char)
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
