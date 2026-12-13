"""Terminal tables made from styled cells, measured in display columns."""
try:
    from prompt_toolkit.utils import get_cwidth
except ImportError:  # Plain mode also works without the enhanced terminal.
    import unicodedata

    def get_cwidth(text):
        return sum(2 if unicodedata.east_asian_width(c) in 'WF' else 1
                   for c in text if not unicodedata.combining(c))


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


def _size(cell):
    return sum(get_cwidth(text) for _, text in cell)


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


def table(rows, width, alignment=None):
    count = len(rows[0])
    available = width - (count - 1) * 2
    if available < 5 * count:
        for row in rows[1:] or [rows[0]]:
            for title, value in zip(rows[0], row):
                if row is not rows[0]:
                    yield from title
                    yield 'class:tool.muted', '  '
                yield from value
                yield '', '\n'
        return
    widths = [max(2, max(map(_size, column))) for column in zip(*rows)]
    # Freeze short columns first, then share the remaining space.
    for remaining, j in enumerate(sorted(range(count), key=widths.__getitem__), 0):
        widths[j] = min(widths[j], available // (count - remaining))
        available -= widths[j]
    for i, row in enumerate(rows):
        yield from _row(row, widths, alignment or ['left'] * count)
        if not i:
            yield 'class:tool.muted', '─' * (sum(widths) + 2 * (count - 1)) + '\n'


def plain_table(rows, width):
    cells = [[[(('class:heading' if i == 0 else ''), str(value).replace('\t', '    '))]
              for value in row] for i, row in enumerate(rows)]
    yield from table(cells, width)
