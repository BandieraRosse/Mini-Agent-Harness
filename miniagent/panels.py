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


def summary_rows(ui):
    from .transcript import usage_values
    totals = ui.usage_provider() if ui.usage_provider else ui.local_usage
    values = usage_values(totals)
    label = '恢复后累计' if totals.get('partial_history') else '本会话累计'
    rows = [(label, values['total'] + ' tokens'), ('输入', values['input']), ('输出', values['output'])]
    if 'traffic' in values:
        rows.append(('流量', values['traffic']))
    if totals.get('compression'):
        rows.append(('压缩请求', values['compression']))
    if ui.context_provider:
        used, limit = ui.context_provider()
        rows.extend([('', ''), ('上下文', f'约 {used:,} / {limit:,}（{used / limit:.1%}）')])
        window = ui.window_provider() if ui.window_provider else None
        if window is not None:
            rows.append(('自动压缩', f'还可用约 {max(0, limit - used):,} tokens · 已压缩 {ui.compaction_count()} 次'))
            rows.append(('配置窗口', f'{window:,} tokens'))
    return rows


class UsageTabs:
    pages = (('summary', '概览'), ('tools', '工具'), ('turns', '逐轮'), ('windows', '窗口'), ('performance', '性能'))
    # Piped output is also consumed by diagnostic scripts.
    export_pages = (('diagnostics', '概览'), ('windows', '窗口'), ('turn_report', '逐轮'), ('tool_report', '工具'),
                    ('calls', '明细'), ('performance', '性能'), ('budget', '预算'), ('audit', '审计'),
                    ('history', '历史'), ('logs', '压缩日志'))

    def __init__(self, app, render):
        self.app = app
        self.render = render
        self.index = 0

    def page(self, index):
        if type(index) is not int or not 0 <= index < len(self.pages):
            raise ValueError('无效用量标签')
        return self._render(*self.pages[index])

    def _render(self, key, name):
        panel = Panel('会话用量 · ' + name, self.app.ui._safe, tables=self.app.ui.editor is not None)
        panel.tabs = self
        self.render(self.app, key, panel)
        return panel

    def heading(self, width):
        title = f'会话用量  {self.index + 1}/{len(self.pages)}'
        hint = '    ← → 切换'
        return title + hint if get_cwidth(title + hint) <= width else title

    def bar(self, width):
        items = [('class:tab-active', f'【{name}】') if i == self.index else ('class:tab', f'  {name}  ')
                 for i, (_, name) in enumerate(self.pages)]
        if sum(get_cwidth(text) for _, text in items) <= width:
            return items
        return [('', '← '), items[self.index], ('', ' →')] if width >= 12 else [items[self.index]]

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
            pages = [] if selected is None else [self.pages[selected]]
        else:
            pages = self.export_pages
        for key, name in pages:
            panel = self._render(key, name)
            ui.print(panel.title + '\n' + panel.text())
