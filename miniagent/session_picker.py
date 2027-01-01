"""Workspace session search. Keep conversation text out of rendered menu rows."""
import asyncio
from datetime import datetime
from time import monotonic

from .input import MenuBack
from .presentation import _clip, terminal_text
from .tables import get_cwidth


def local_date(stamp, now):
    try:
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone()
        days = (now.date() - date.date()).days
        minutes = int((now - date).total_seconds() // 60)
        if days == 0 and minutes >= 0:
            if minutes < 60:
                return "今天", f"{minutes} 分钟前" if minutes else "刚刚"
            return "今天", f"{minutes // 60} 小时前"
        if days == 1:
            return "昨天", date.strftime("昨天 %H:%M")
        return "更早", date.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, OSError):
        return "更早", "时间未知"


def session_label(row, now, width, state=""):
    group, stamp = local_date(row["updated_at"], now)
    prefix = stamp + " " * max(2, 13 - get_cwidth(stamp))
    suffix = f"  ·  {state}" if state else ""
    title = terminal_text(row["title"]).strip() or "未命名"
    return group, prefix + _clip(title, max(6, width - get_cwidth(prefix + suffix))) + suffix


def resume_choices(session, *, sending=False, preview=False):
    rows = session.list_saved(brief=True)[:30]
    now = datetime.now().astimezone()
    for row in rows:
        if not sending or row["id"] != session.data["id"]:
            yield row["id"], session_label(row, now, 72)[1]
    if sending:
        return
    yield "latest", "预览最近的会话" if preview else "恢复最近的会话"
    if not preview:
        yield "manage", "会话管理"


class SessionChoices:
    """Key bindings only consult memory. Let the async completer populate it."""

    def __init__(self, app, *, sending=False, viewing=False):
        self.viewing = viewing
        self.app = app
        self.sending = sending
        self.key = None
        self.expires = 0
        self.rows = ()

    def _key(self):
        return self.app.session.data['id'], self.viewing or self.app.ui._busy

    def _fresh(self):
        return self.key == self._key() and monotonic() < self.expires

    def __call__(self):
        return self.rows if self._fresh() else ()

    async def refresh_async(self):
        if self._fresh():
            return
        key = self._key()
        choices = resume_choices(self.app.session, sending=self.sending, preview=key[1])
        try:
            rows = await asyncio.to_thread(tuple, choices)
        except (OSError, ValueError):
            return
        self.key, self.rows, self.expires = key, rows, monotonic() + 5


class SessionPicker:
    def __init__(self, manager, query, *, preview_width=None):
        self.manager = manager
        self.ui = manager.app.ui
        self.query = query
        self.rows = {}
        self.search_task = None
        self.session = manager.session
        self.preview = preview_width is not None
        width = preview_width or (self.ui.editor.app.output.get_size().columns if self.ui.editor else 100)
        now = datetime.now().astimezone()
        for row in self.session.list_saved(brief=True):
            state = row['id'][-8:] if self.preview else manager.state(row)
            if row["id"] == manager.session.data["id"] and manager.session.viewer:
                state = "当前只读"
            row["group"], row["label"] = session_label(row, now, width - 4, state)
            self.rows[row["id"]] = row
        if query.strip():
            for identifier, row in self.rows.items():
                row['search'] = self._body(identifier)

    def _body(self, identifier):
        try:
            path = self.session.directory / f'{identifier}.json'
            return self.session.saved_row(path, searchable=True)['search']
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return ''

    async def _search(self, request, menu, app):
        await asyncio.sleep(.12)
        for identifier, row in self.rows.items():
            if menu.request() is not request or not self.query.strip():
                return
            if 'search' in row:
                continue
            row['search'] = await asyncio.to_thread(self._body, identifier)
            if menu.request() is not request:
                return
            if self.query.strip().casefold() in row['search']:
                if accept := request.pop('accept_match', None):
                    accept(identifier)
                    return
                selected = request['options'][request['index']][0]
                self.filter(request, self.query)
                request['index'] = next((i for i, item in enumerate(request['options']) if item[0] == selected), 0)
                app.invalidate()
        if request['options'][0][0] is None:
            self.filter(request, self.query)
            app.invalidate()

    def search(self, request, text, menu, app):
        request.pop('accept_match', None)
        self.filter(request, text)
        if self.search_task and not self.search_task.done():
            self.search_task.cancel()
        if text.strip() and any('search' not in row for row in self.rows.values()):
            if request['options'][0][0] is None:
                request['options'] = [(None, '正在搜索会话正文…')]
            self.search_task = app.create_background_task(self._search(request, menu, app))

    def matches(self):
        options, headings = [], {}
        query = self.query.strip().casefold()
        group = None
        for identifier, row in self.rows.items():
            if query and not (query in row["title"].casefold() or query in row.get('search', '') or query in identifier):
                continue
            if group != row["group"]:
                group = row["group"]
                headings[len(options)] = group
            options.append((identifier, row["label"]))
        if not query and not self.preview:
            headings[len(options)] = "管理"
            options.append(("manage", "会话操作、归档、工作区和存储"))
        return options, headings

    def title(self):
        return ("只读预览 · 搜索  " if self.preview else "会话 · 搜索  ") + self.ui._safe(self.query)

    def filter(self, request, text):
        self.query = text
        options, headings = self.matches()
        options = options or [(None, "没有匹配的会话")]
        lines = []
        for index in range(len(options)):
            lines.append(index + sum(h <= index for h in headings))
        request.update(options=options, headings=headings, lines=lines, index=0, label=self.title())

    def run(self):
        selected = None
        while True:
            options, headings = self.matches()
            if not self.ui.editor and not options:
                self.ui.notice("没有匹配的会话。")
                return
            result = self.ui.choose(self.title(), options or [(None, "没有匹配的会话")],
                                    headings=headings, default=selected, picker=self)
            if not result:
                return
            if result in ("manage", ("details", "manage")):
                return self.manager.menu()
            if isinstance(result, tuple):
                _, selected = result
                try:
                    row = self.rows[selected]
                    if 'count' not in row:
                        row = self.session.saved_row(self.session.directory / f'{selected}.json')
                    return self.manager.actions(row, back=True)
                except MenuBack:
                    continue
            if result != self.manager.session.data["id"] or self.manager.session.viewer:
                self.manager.app.load(result)
            return


def _preview_panel(manager, identifier):
    from .panels import Panel
    session = manager.session
    identifier = session._resolve_id(identifier)
    data = session._read_session(identifier, live=True)
    panel = Panel(f"只读预览 · {identifier}", manager.app.ui._safe)
    remaining = 24000
    lines = []
    for message in reversed(data['messages']):
        text = message.get('content')
        if message['role'] not in ('user', 'assistant') or not text:
            continue
        label = '用户' if message['role'] == 'user' else '助手'
        lines.append(f"{label} › {text[-remaining:]}")
        remaining -= len(text) + 6
        if remaining <= 0:
            panel.print('… 仅显示最近的对话')
            break
    panel.print('\n\n'.join(reversed(lines)) or '暂无对话正文')
    return dict(kind='panel', label=panel.title, panel=panel, lines=[0])


def running_preview(app, argument):
    if argument == 'manage':
        raise ValueError('运行中仅可预览会话，请在任务结束后管理。')
    manager = app.manager
    def preview(identifier):
        return lambda: _preview_panel(manager, identifier)
    if argument:
        return preview(argument)
    width = app.ui.editor.app.output.get_size().columns
    def listing():
        picker = SessionPicker(manager, '', preview_width=width)
        request = dict(kind='choose', picker=picker, preview=preview)
        picker.filter(request, '')
        return request
    return listing


def register_picker_keys(bindings, menu, finish):
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.keys import Keys
    from .input import grapheme_boundaries

    active = Condition(lambda: bool((menu.request() or {}).get('picker')))
    details_allowed = active & Condition(lambda: not (menu.request() or {}).get('preview'))

    @bindings.add("right", filter=details_allowed, eager=True)
    def details(event):
        request = menu.request()
        selected = request["options"][request["index"]][0]
        if selected:
            finish(("details", selected))

    @bindings.add(Keys.Any, filter=active)
    @bindings.add(Keys.BracketedPaste, filter=active, eager=True)
    @bindings.add("backspace", filter=active, eager=True)
    @bindings.add("c-u", filter=active, eager=True)
    def search(event):
        request = menu.request()
        if not request or not request.get('picker'):
            return
        picker = request["picker"]
        query = picker.query
        key = event.key_sequence[-1].key
        if key == Keys.ControlH:
            query = query[:grapheme_boundaries(query)[-2]] if query else ""
        elif key == Keys.ControlU:
            query = ""
        elif event.data and event.data.isprintable():
            query += event.data
        else:
            return
        picker.search(request, query, menu, event.app)
