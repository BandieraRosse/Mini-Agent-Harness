"""Read-only command output, independent of transcript events and picker options."""
import asyncio

from .tables import _wrap, get_cwidth, plain_table, status_lines


TITLES = {"/status": "状态", "/usage": "会话用量", "/stats": "会话用量", "/help": "帮助",
          "/jobs": "后台任务", "/logs": "压缩诊断", "/skills": "Skills"}


def is_panel(command, argument):
    return command in TITLES and not (command == '/skills' and argument)


class Panel:
    tabs = None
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


class UsageTabs:
    pages = (('summary', '概览'), ('windows', '窗口'), ('turns', '逐轮'), ('tools', '工具'),
             ('calls', '明细'), ('performance', '性能'), ('budget', '预算'), ('audit', '审计'),
             ('history', '历史'), ('logs', '压缩日志'))

    def __init__(self, app, render):
        self.app = app
        self.render = render
        self.index = 0

    def page(self, index):
        if type(index) is not int or not 0 <= index < len(self.pages):
            raise ValueError('无效用量标签')
        key, name = self.pages[index]
        panel = Panel('会话用量 · ' + name, self.app.ui._safe, tables=self.app.ui.editor is not None)
        panel.tabs = self
        self.render(self.app, key, panel)
        return panel

    def heading(self, width):
        labels = [name for _, name in self.pages]
        labels[self.index] = f'【{labels[self.index]}】'
        prefix = f'用量 {self.index + 1}/{len(labels)}  '
        full = prefix + '  '.join(labels)
        if get_cwidth(full) <= width:
            return full
        return prefix + '← ' + labels[self.index] + ' →'

    def switch(self, menu, request, app, step):
        self.index = (self.index + step) % len(self.pages)
        pending = Panel('会话用量', self.app.ui._safe)
        pending.tabs = self
        pending.notice('正在加载…')
        request.update(panel=pending, index=0, lines=[0])
        app.create_background_task(self._load(menu, request, pending, self.index))

    async def _load(self, menu, request, pending, index):
        try:
            page = await asyncio.to_thread(self.page, index)
        except (ValueError, OSError, RuntimeError) as error:
            page = Panel('会话用量', self.app.ui._safe)
            page.tabs = self
            page.notice(str(error))
        if menu.request() is request and request['panel'] is pending:
            request.update(panel=page, index=0, lines=[0])
            menu.terminal._changed()

    def plain(self, ui):
        if ui.tty:
            selected = ui.choose('会话用量', [(i, name) for i, (_, name) in enumerate(self.pages)], default=0)
            indices = [] if selected is None else [selected]
        else:
            indices = range(len(self.pages))
        for index in indices:
            panel = self.page(index)
            ui.print(panel.title + '\n' + panel.text())
