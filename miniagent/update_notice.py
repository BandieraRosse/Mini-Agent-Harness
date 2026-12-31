"""Non-interactive release notice in the terminal transcript."""

from . import __version__
from .presentation import terminal_text
from .tables import _wrap, get_cwidth
from .transcript import TextRecord


class UpdateNotice(TextRecord):
    def __init__(self, version, summary):
        versions = f'  {__version__} → {version}'
        note = ''
        if isinstance(summary, str):
            clean = ' '.join(terminal_text(summary[:80]).split())
            note = ''.join(c for c in clean if c.isprintable())
        self.rows = [[('class:goal', '✦ 发现新版本'), ('class:heading', versions)]]
        if note:
            self.rows.append([('', note)])
        self.rows.append([('', '输入 '), ('class:md.code', '/update'), ('', ' 更新')])
        super().__init__('\n'.join(''.join(t for _, t in row) for row in self.rows) + '\n\n', 'notice')

    def render(self, *, enhanced, live=False, width=100, markdown_mode='basic'):
        if width < 22:
            yield '', self.text
            return
        inner = min(width - 4, 64, max(map(get_cwidth, self.text.splitlines())))
        border = 'class:notice'
        yield border, '╭' + '─' * (inner + 2) + '╮\n'
        for row in self.rows:
            if row is self.rows[-1]:
                yield border, '│' + ' ' * (inner + 2) + '│\n'
            for line in _wrap(row, inner):
                yield border, '│ '
                yield from line
                padding = inner - sum(get_cwidth(t) for _, t in line)
                yield border, ' ' * padding + ' │\n'
        yield border, '╰' + '─' * (inner + 2) + '╯\n\n'
