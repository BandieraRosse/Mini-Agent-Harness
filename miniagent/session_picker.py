"""Workspace session search. Keep conversation text out of rendered menu rows."""
from datetime import datetime

from .input import MenuBack
from .presentation import _clip
from .tables import get_cwidth


def local_date(stamp):
    try:
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone()
        days = (datetime.now().date() - date.date()).days
        if days in (0, 1):
            return ("今天" if not days else "昨天", date.strftime("%H:%M"))
        return "更早", date.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, OSError):
        return "更早", ""


class SessionPicker:
    def __init__(self, manager, query):
        self.manager = manager
        self.ui = manager.app.ui
        self.query = query
        self.rows = {}
        width = self.ui.editor.app.output.get_size().columns if self.ui.editor else 100
        for row in manager.session.list_saved(searchable=True):
            row["group"], stamp = local_date(row["updated_at"])
            state = manager.state(row)
            if row["id"] == manager.session.data["id"] and manager.session.viewer:
                state = "当前只读"
            suffix = f"  ·  {state}  ·  {stamp}"
            title = _clip(self.ui._safe(row["title"] or "未命名"), max(6, width - get_cwidth(suffix) - 4))
            row["label"] = title + suffix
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
            if result != self.manager.session.data["id"]:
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
