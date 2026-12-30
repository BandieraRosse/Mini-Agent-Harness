"""Terminal tables made from styled cells, measured in display columns."""
import unicodedata

_get_cwidth = None


def get_cwidth(text):
    global _get_cwidth
    if _get_cwidth is None:
        try:
            from prompt_toolkit.utils import get_cwidth as pt_cwidth
            _get_cwidth = pt_cwidth
        except ImportError:  # Plain mode also works without the enhanced terminal.
            def _fallback(value):
                return sum(2 if unicodedata.east_asian_width(c) in 'WF' else 1
                           for c in value if not unicodedata.combining(c))
            _get_cwidth = _fallback
    return _get_cwidth(text)


def clip_middle(text, limit):
    """Keep both ends of paths and diagnostics within a terminal cell budget."""
    def cells(c):
        if unicodedata.combining(c):
            return 0
        return 2 if unicodedata.east_asian_width(c) in "WF" else 4 if c == "\t" else 1

    def take(chars, budget):
        for char in chars:
            budget -= cells(char)
            if budget < 0:
                break
            yield char

    if len(text) <= limit and sum(map(cells, text)) <= limit:
        return text
    left = limit // 2
    return "".join(take(text, left)) + "…" + "".join(take(reversed(text), limit - left - 1))[::-1]


def _wrap(cell, limit):
    lines = [[]]
    used = 0
    for style, text in cell:
        part = ''
        for char in text:
            size = get_cwidth(char)
            if used + size > limit or char == '\n':
                if part:
                    lines[-1].append((style, part))
                part, used = '', 0
                lines.append([])
            if char != '\n':
                part += char
                used += size
        if part:
            lines[-1].append((style, part))
    return lines


def preview_rows(text, width, *, edges=False, count=3):
    """Keep the last screen rows, optionally with a fixed head, after wrapping."""
    rows = [''.join(part for _, part in row)
            for row in _wrap([('', text.rstrip('\n').expandtabs(4))], max(2, width - 4))]
    if not edges:
        return rows[-count:]
    if len(rows) <= count * 2:
        return rows
    return [*rows[:count], '…', *rows[-count:]]


def status_lines(rows, width):
    """Wrap values under their first column, including wide terminal characters."""
    indent = 12 if width >= 36 else 0
    for key, value in rows:
        if not key:
            yield []
            continue
        label = [('class:stats', key)]
        if not indent:
            yield label
        for i, line in enumerate(_wrap([('', value)], max(2, width - indent))):
            prefix = label if indent and not i else []
            yield prefix + [('', ' ' * (indent - _size(prefix)))] + line


def _size(cell):
    return sum(get_cwidth(text) for _, text in cell)


def _cell_width(cell):
    text = ''.join(text for _, text in cell)
    return max(map(get_cwidth, text.split('\n')))


def _row(cells, widths, alignment):
    columns = [_wrap(cell, limit) for cell, limit in zip(cells, widths)]
    for i in range(max(map(len, columns))):
        for j, column in enumerate(columns):
            line = column[i] if i < len(column) else []
            space = widths[j] - _size(line)
            left = {'right': space, 'center': space // 2}.get(alignment[j], 0)
            if left:
                yield '', ' ' * left
            yield from line
            if j + 1 < len(columns):
                yield '', ' ' * (space - left + 2)
        yield '', '\n'


def _vertical_row(header, row):
    for title, value in zip(header, row):
        if row is not header:
            yield from title
            yield 'class:tool.muted', '  '
        yield from value
        yield '', '\n'


def table_rows(rows, width, alignment=None):
    """Keep the header and each logical row separate for interactive tables."""
    count = len(rows[0])
    available = width - (count - 1) * 2
    if available < 5 * count:
        yield [] if len(rows) > 1 else list(_vertical_row(rows[0], rows[0]))
        for row in rows[1:]:
            yield list(_vertical_row(rows[0], row))
        return
    widths = [max(2, max(map(_cell_width, column))) for column in zip(*rows)]
    # Freeze short columns first, then share the remaining space.
    for remaining, j in enumerate(sorted(range(count), key=widths.__getitem__), 0):
        widths[j] = min(widths[j], available // (count - remaining))
        available -= widths[j]
    for i, row in enumerate(rows):
        parts = list(_row(row, widths, alignment or ['left'] * count))
        if not i:
            parts.append(('class:tool.muted', '─' * (sum(widths) + 2 * (count - 1)) + '\n'))
        yield parts


def table(rows, width, alignment=None):
    for parts in table_rows(rows, width, alignment):
        yield from parts


def plain_table(rows, width):
    cells = [[[(('class:heading' if i == 0 else ''), str(value).replace('\t', '    '))]
              for value in row] for i, row in enumerate(rows)]
    yield from table(cells, width)
