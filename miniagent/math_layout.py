"""Bounded display environments. Cells reuse the same linear math as inline replies."""
import re

from .tables import get_cwidth


_ENVIRONMENT = re.compile(r'\\begin\{([a-z]+)\}(.*)\\end\{\1\}', re.DOTALL)
_SPACING = re.compile(r'\[\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)\s*(?:pt|mm|cm|em|ex)\s*\]')
_MAX_ROWS = 16
_MAX_CELLS = 16


def _cells(row, render):
    # Unknown commands or a separator inside a group leave an invalid cell.
    # Reject the entire environment rather than showing a partial calculation.
    parts = row.split('&')
    if len(parts) > _MAX_CELLS:
        return
    cells = []
    for part in parts:
        part = part.strip()
        value = render(part) if part else ''
        if value is None:
            return
        cells.append(value)
    return cells if any(cells) else None


def _aligned(body, width, render):
    rows = body.strip().removesuffix(r'\\').split(r'\\')
    if len(rows) > _MAX_ROWS:
        return
    grid = []
    for index, row in enumerate(rows):
        row = row.strip()
        if row.startswith('['):
            # Only a known distance immediately after a row break may disappear.
            spacing = _SPACING.match(row)
            if not index or not spacing:
                return
            row = row[spacing.end():]
        cells = _cells(row, render)
        if not cells:
            return
        grid.append(cells)
    return _align(grid, width)


def _align(grid, width):
    widths = [0] * max(map(len, grid))
    for cells in grid:
        for i, text in enumerate(cells):
            widths[i] = max(widths[i], get_cwidth(text))
    # Align right/left pairs around '&'. Drop padding as a unit on narrow screens.
    required = sum(widths) + len(widths) - 1 + (len(widths) - 1) // 2
    if required > min(width, 256):
        return '\n'.join(' '.join(filter(None, cells)) for cells in grid)
    lines = []
    for cells in grid:
        parts = []
        for i, text in enumerate(cells):
            padding = ' ' * (widths[i] - get_cwidth(text))
            if i:
                parts.append(' ' if i % 2 else '  ')
            parts.append(text + padding if i % 2 else padding + text)
        lines.append(''.join(parts).rstrip())
    return '\n'.join(lines)


_ENVIRONMENTS = {'aligned': _aligned}


def render_display(body, width, render):
    """Only display math can opt into structured layout; never execute TeX."""
    if r'\begin' not in body:
        return render(body)
    if body.startswith(r'\boxed{') and body.endswith('}'):
        body = body[len(r'\boxed{'):-1].strip()
    match = _ENVIRONMENT.fullmatch(body)
    if match and (layout := _ENVIRONMENTS.get(match[1])):
        return layout(match[2], width, render)
