"""Workspace session search. Keep conversation text out of rendered menu rows."""
from datetime import datetime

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


def resume_choices(session, *, sending=False):
    rows = session.list_saved()[:30]
    now = datetime.now().astimezone()
    for row in rows:
        if not sending or row["id"] != session.data["id"]:
            yield row["id"], session_label(row, now, 72)[1]
    if sending:
        return
    yield "latest", "恢复最近的会话"
    yield "manage", "会话管理"


class SessionPicker:
    def __init__(self, manager, query):
        self.manager = manager
        self.ui = manager.app.ui
        self.query = query
        self.rows = {}
        width = self.ui.editor.app.output.get_size().columns if self.ui.editor else 100
        now = datetime.now().astimezone()
        for row in manager.session.list_saved(searchable=True):
            state = manager.state(row)
            if row["id"] == manager.session.data["id"] and manager.session.viewer:
                state = "当前只读"
            row["group"], row["label"] = session_label(row, now, width - 4, state)
            self.rows[row["id"]] = row

    def matches(self):
        options, headings = [], {}
        query = self.query.strip().casefold()
        group = None
        for identifier, row in self.rows.items():
            if query and not (query in row["title"].casefold() or query in row["search"] or query in identifier):
                continue
            if group != row["group"]:
                group = row["group"]
                headings[len(options)] = group
            options.append((identifier, row["label"]))
        if not query:
            headings[len(options)] = "管理"
            options.append(("manage", "会话操作、归档、工作区和存储"))
        return options, headings

    def title(self):
        return "会话 · 搜索  " + self.ui._safe(self.query)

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
                    return self.manager.actions(self.rows[selected], back=True)
                except MenuBack:
                    continue
            if result != self.manager.session.data["id"] or self.manager.session.viewer:
                self.manager.app.load(result)
            return


def register_picker_keys(bindings, terminal, finish):
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.keys import Keys
    from .input import grapheme_boundaries

    active = Condition(lambda: bool((terminal._request or {}).get("picker")))

    @bindings.add("right", filter=active, eager=True)
    def details(event):
        request = terminal._request
        selected = request["options"][request["index"]][0]
        if selected:
            finish(("details", selected))

    @bindings.add(Keys.Any, filter=active)
    @bindings.add(Keys.BracketedPaste, filter=active, eager=True)
    @bindings.add("backspace", filter=active, eager=True)
    @bindings.add("c-u", filter=active, eager=True)
    def search(event):
        request = terminal._request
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
        picker.filter(request, query)
