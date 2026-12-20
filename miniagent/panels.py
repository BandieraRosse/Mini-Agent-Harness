"""Read-only command output, independent of transcript events and picker options."""
from .tables import _wrap, plain_table, status_lines


TITLES = {"/status": "状态", "/usage": "会话用量", "/stats": "会话用量", "/help": "帮助",
          "/jobs": "后台任务", "/logs": "压缩诊断", "/skills": "Skills"}


def is_panel(command, argument):
    return command in TITLES and not (command == '/skills' and argument)


class Panel:
    def __init__(self, title, safe, *, tables=True):
        self.title = title
        self.safe = safe
        self.editor = True if tables else None
        self.blocks = []
        self._width = None

    def print(self, text):
        self.blocks.append(('text', self.safe(str(text)).replace('\t', '    ')))

    notice = print

    def table(self, rows):
        self.blocks.append(('table', [[self.safe(str(v)) for v in row] for row in rows]))

    def status(self, rows):
        self.blocks.append(('status', rows))

    def _lines(self, width):
        for kind, value in self.blocks:
            if kind == 'status':
                yield from status_lines(value, width)
            elif kind == 'table':
                yield from _wrap(plain_table(value, width), width)
            else:
                yield from _wrap([('', value)], width)

    def fragments(self, request, width):
        # Two cells on each side, including the scrollbar on the right.
        width = max(2, width - 4)
        if self._width != width:
            lines = list(self._lines(width)) or [[]]
            self._parts = [part for line in lines for part in [('', '  '), *line, ('', '\n')]][:-1]
            self._count = len(lines)
            self._width = width
        request['lines'] = range(self._count)
        request['index'] = min(request['index'], self._count - 1)
        return self._parts

    def text(self):
        lines = []
        for kind, value in self.blocks:
            if kind == 'status':
                lines.extend(f'{key}: {text}' if key else '' for key, text in value)
            elif kind == 'table':
                lines.extend('  '.join(row) for row in value)
            else:
                lines.append(value)
        return '\n'.join(lines)
