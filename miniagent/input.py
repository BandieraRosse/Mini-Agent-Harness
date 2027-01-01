"""Small command menu and Unicode editing helpers for the optional terminal UI.

Text positions are Python character offsets, never terminal display columns. The
cluster rules cover mixed CJK/Latin input, combining marks and common emoji; this
is deliberately not a full implementation of Unicode text segmentation.
"""

import asyncio
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import unicodedata

from .live_action import ActionEvent as ActionEvent

def _completion_types():
    try:
        from prompt_toolkit.completion import CompleteEvent, Completion
    except ImportError as exc:
        raise ImportError("Install mini-agent-harness[terminal] for enhanced input") from exc
    return Completion, CompleteEvent


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    arguments: str = ""
    choices: tuple = ()
    aliases: tuple = ()


COMMON = frozenset("clear resume status model permissions skills search settings compact clarify goal shell diff help quit".split())


COMMANDS = (
    Command("clear", "清空当前对话并开始新会话"),
    Command("resume", "搜索、恢复和管理会话，任务中只读预览", "[ID|latest|manage]", ("latest", "manage")),
    Command("status", "查看模型、权限、目录与会话"),
    Command("model", "切换 API 来源、模型与思考档位", "[名称 [档位]|refresh]"),
    Command("permissions", "查看或切换操作权限", "[ask|trust|read-only|rules|reset]", ("ask", "trust", "read-only", "rules", "reset"), ("approval",)),
    Command("session", "搜索并切换当前项目会话", "[关键词]"),
    Command("send", "向同项目的会话发送消息", "会话ID 消息"),
    Command("manager", "搜索、查看、归档或清理会话", "[关键词]"),
    Command("view", "只读查看会话", "[ID|latest]"),
    Command("takeover", "停止已转入后台的任务并接管，不抢占前台任务"),
    Command("detach", "释放会话控制权并只读查看"),
    Command("rename", "重命名当前会话", "标题"),
    Command("archive", "归档会话", "[ID]"),
    Command("api", "查看或选择协议", "[auto|responses|chat]", ("auto", "responses", "chat")),
    Command("thinking", "只调整当前模型的思考档位", "[档位]"),
    Command("skills", "刷新或管理 Skill", "[操作]"),
    Command("search", "查看或保存联网搜索和网页读取开关", "[auto|native|bing|exa|off]", ("auto", "native", "bing", "exa", "off", "on")),
    Command("usage", "会话与工具用量 · ← → 切换标签"),
    Command("continue", "恢复等待结果、中断或达到轮次上限的任务"),
    Command("jobs", "查看当前进程及近期命令的状态"),
    Command("shell", "打开本地交互终端，输入 exit 返回会话"),
    Command("diff", "查看 Git 工作区全部改动（含其他会话）"),
    Command("cancel", "停止指定的后台任务", "JOB_ID"),
    Command("new", "开始新会话，保留旧会话供恢复"),
    Command("settings", "配置密钥、协议、思考显示和终端偏好"),
    Command("compact", "压缩较早的对话上下文", "[本次压缩要求]"),
    Command("clarify", "先只读调查，再澄清影响交付的要求", "[任务]"),
    Command("goal", "设置、查看、暂停或恢复目标", "[目标|status|pause|resume|clear]", ("status", "pause", "resume", "clear")),
    Command("help", "显示命令和快捷键"),
    Command("media", "添加附件或截图", "[路径|paste|screenshot|#编号|clear]",
            ("paste", "screenshot", "clear"), ("image",)),
    Command("workspaces", "查看工作目录与会话数量"),
    Command("update", "检查并安装 MiniAgent 更新"),
    Command("quit", "保存会话并退出（也可用 /exit）", aliases=("exit",)),
    Command("save", "保存当前会话"),
)


def help_text():
    lines = ["常用命令"]
    for section, names in (("", COMMON), ("按需显示", {"continue", "jobs", "takeover"}),
                           ("高级命令（输入前缀补全）", {"media", "usage", "send"})):
        if section:
            lines.extend(["", section])
        for command in COMMANDS:
            if command.name not in names:
                continue
            usage = f"/{command.name} {command.arguments}".rstrip()
            lines.append(f"{usage:<27} {command.description}")
    lines.extend(["/resume manage 管理归档与工作区；/skills help 查看 Skill 管理。",
                  "/usage 查看用量；/logs 压缩诊断；/cancel JOB_ID 停止进程。"])
    lines.extend([
        "",
        "增强输入：输入 / 显示菜单；↑/↓ 选择，Tab 补全，Enter 执行。",
        "任务开头输入 $ 后可用 Tab 补全 Skill 名称。",
        "运行中按 Enter 排队；空输入时再按 Enter 跳过 3 秒撤回等待，Shift+← 撤回最新一条。",
        "Ctrl+T 切换工具摘要/详情；执行中即时切换，输入时可查看历史工具调用。",
        "Enter 提交；Alt+Enter 或 Ctrl+J 换行；支持直接粘贴多行，大段粘贴自动折叠。",
        "↑/↓ 支持按显示行快速跳转与行首/行尾跳转；←/→、Backspace、Delete 按字符操作；Ctrl+W 删除词或汉字。",
        "增强终端运行中按 Esc 暂停并保留进程。有选区时 Ctrl+C 复制，否则清空草稿或打开任务菜单。Ctrl+D 在空输入时退出。",
        "普通输入：行末反斜杠续行，或 /paste 后单独输入 /end 提交。",
    ])
    return "\n".join(lines)


def register_paging(bindings, scroll):
    from prompt_toolkit.keys import Keys
    up = (Keys.PageUp, Keys.ShiftPageUp, Keys.ControlPageUp, Keys.ControlShiftPageUp)
    down = (Keys.PageDown, Keys.ShiftPageDown, Keys.ControlPageDown, Keys.ControlShiftPageDown)
    def move(event):
        scroll(-1 if event.key_sequence[-1].key in (*up, 'u') else 1)
    for key in (*up, *down):
        bindings.add(key, eager=True)(move)
        bindings.add('escape', key, eager=True)(move)
    for key in ('u', 'd'):
        bindings.add('c-g', key, eager=True)(move)


def register_approval(bindings, terminal, approving, shown_approval):
    @bindings.add('y', filter=approving, eager=True)
    @bindings.add('Y', filter=approving, eager=True)
    @bindings.add('n', filter=approving, eager=True)
    @bindings.add('N', filter=approving, eager=True)
    @bindings.add('a', filter=approving, eager=True)
    @bindings.add('A', filter=approving, eager=True)
    def approve(event):
        with terminal._lock:
            pending = terminal._approval
            if pending is None or pending is not shown_approval():
                return
            answer = event.data.lower()
            if answer == 'a' and pending.get('rule') is None:
                return
            pending['allowed'] = answer in {'y', 'a'} and not terminal._stopping
            if pending['allowed'] and answer == 'a':
                terminal.approval_rules.add(pending['rule'])
            terminal._approval = None
            terminal._changed()
            pending['event'].set()


class MenuBack(Exception):
    """Escape in a nested terminal prompt returns to its parent."""


class TurnPaused(KeyboardInterrupt):
    """Escape stopped the current action without cancelling shell jobs."""


class TaskMenu:
    """A nonblocking picker tied to one running action, never to the next one."""

    options = (("stop", "1. 取消任务    停止当前任务，留在 MiniAgent"),
               ("background", "2. 后台运行    退出界面，让当前任务继续运行"),
               ("exit", "3. 退出        停止任务并退出 MiniAgent"))

    def can_detach(self):
        ui = self.terminal
        return (ui.release and ui._accept_followups and not ui._pending_inputs
                and ui._approval is None)

    def __init__(self, terminal):
        self.terminal = terminal
        self.pending = None

    def active(self):
        ui = self.terminal
        if self.pending and self.pending.get('local') and (ui._approval or ui._stopping or not ui._accept_followups):
            self.pending = None
        return self.pending is not None and self.pending['action'] is ui._cancel_event

    def local_command(self, text):
        ui = self.terminal
        with ui._lock:
            if not ui.running_command or not self.accepting_followups():
                return False
            try:
                request = ui.running_command(text)
            except (ValueError, OSError, RuntimeError) as error:
                ui.error(str(error))
                return False
            if request:
                self._open_local(request)
            return True

    def _open_local(self, request):
        ui = self.terminal
        if callable(request):
            from .panels import Panel
            panel = Panel('正在加载…', ui._safe)
            self.pending = dict(kind='panel', panel=panel, label=panel.title, lines=[0],
                                action=ui._cancel_event, index=0, local=True)
            ui._app.create_background_task(self._load_local(self.pending, request))
        elif 'apply' in request:
            request['apply']()
            self.pending = None
        else:
            self.pending = dict(request, action=ui._cancel_event, index=request.get('index', 0), local=True)

    def refresh(self):
        request = self.request()
        if not request or not request.get('refresh'):
            return
        options = request['refresh']()
        if options != request['options']:
            selected = request['options'][request['index']][0]
            index = next((i for i, (key, _) in enumerate(options) if key == selected), 0)
            request.update(options=options, lines=range(len(options)), index=index)
            self.terminal._changed()

    async def _load_local(self, pending, load):
        try:
            request = await asyncio.to_thread(load)
            with self.terminal._lock:
                if self.active() and self.pending is pending:
                    self._open_local(request)
                    self.terminal._changed()
        except (ValueError, OSError, RuntimeError) as error:
            with self.terminal._lock:
                if self.active() and self.pending is pending:
                    self.pending = None
                    self.terminal.error(str(error))

    def request(self):
        request = self.pending if self.active() else self.terminal._request
        return request if request and request['kind'] in ('choose', 'panel') else None

    def fragments(self):
        request = self.request()
        if not request:
            return []
        if 'panel' in request:
            return request['panel'].fragments(request, self.terminal._app.output.get_size().columns)
        rows = []
        for index, (_, label) in enumerate(request['options']):
            if index in request['headings']:
                rows.append(('class:notice', '  ' + request['headings'][index] + '\n'))
            prefix = '› ' if index == request['index'] else '  '
            end = '\n' if index + 1 < len(request['options']) else ''
            rows.append(('class:stats bold' if index == request['index'] else '', '  ' + prefix + label + end))
        return rows

    def register_keys(self, bindings, choosing, move_menu, finish):
        from prompt_toolkit.filters import Condition
        panel = Condition(lambda: 'panel' in (self.request() or {}))

        tabs_active = Condition(lambda: bool(getattr((self.request() or {}).get('panel'), 'tabs', None)))

        @bindings.add('left', filter=tabs_active, eager=True)
        @bindings.add('right', filter=tabs_active, eager=True)
        def switch(event):
            request = self.request()
            tabs = request['panel'].tabs
            step = -1 if event.key_sequence[-1].key == 'left' else 1
            move_menu(-request['index'])
            tabs.switch(self, request, event.app, step)

        @bindings.add('home', filter=panel, eager=True)
        @bindings.add('end', filter=panel, eager=True)
        def jump(event):
            move_menu(len(self.request()['lines']) * (-1 if event.key_sequence[-1].key == 'home' else 1))

        @bindings.add('up', filter=choosing, eager=True)
        @bindings.add('down', filter=choosing, eager=True)
        def select(event):
            request = self.request()
            if not request:
                return
            step = -1 if event.key_sequence[-1].key == 'up' else 1
            if 'panel' in request:
                move_menu(step)
            else:
                request['index'] = (request['index'] + step) % len(request['options'])

        @bindings.add('enter', filter=choosing, eager=True)
        def choose(event):
            request = self.request()
            if not request:
                return
            if 'panel' in request:
                if request.get('local'):
                    self.pending = None
                else:
                    finish()
                return
            value = request['options'][request['index']][0]
            if value is None and request.get('picker'):
                request['accept_match'] = (lambda key: self.select(request, key)) if 'action' in request else finish
                return
            if 'action' in request:
                self.select(request, value)
            elif value is not None:
                finish(value)

    def accepting_followups(self):
        ui = self.terminal
        return (ui._busy and ui._accept_followups and not ui._stopping and ui._request is None
                and ui._approval is None and not self.active())

    def handle_key(self, buffer, ctrl_c):
        ui = self.terminal
        with ui._lock:
            if ui.live_card is not None and ui._cancel:
                ui._cancel()
            elif self.active():
                self.pending = None
            elif ctrl_c and buffer.text:
                buffer.reset()
            elif not ctrl_c and ui._cancel:
                ui._cancel(keep_jobs=True)
            elif not ui._stopping and ui._cancel_event is not None:
                options = self.options if self.can_detach() else (
                    self.options[0], ("exit", "2. 退出        停止任务并退出 MiniAgent"))
                self.pending = dict(kind="choose", label="任务仍在运行，请选择如何处理", action=ui._cancel_event,
                                    index=0, options=options, headings={}, lines=range(len(options)))
            ui._changed()

    def select(self, request, value):
        ui = self.terminal
        with ui._lock:
            if not self.active() or self.pending is not request:
                return
            self.pending = None
            if request.get("local"):
                self._select_local(request, value)
            elif value == "background":
                if self.can_detach():
                    ui.detached = True
                    ui._app.exit()
            else:
                ui.exit_requested = value == "exit"
                ui._cancel()
            ui._changed()

    def _select_local(self, request, value):
        if value is None:
            return
        try:
            select = request.get('select') or request.get('preview')
            if select:
                if following := select(value):
                    self._open_local(following)
            elif value == 'launch':
                request['launch']()
        except (ValueError, OSError, RuntimeError) as error:
            self.terminal.error(str(error))


def menu_hint(request, choosing, live_card=None):
    if live_card is not None:
        return live_card.footer()
    if request and 'panel' in request:
        if request['panel'].tabs:
            return ' ← → 切换标签 · ↑↓ 滚动 · PgUp/PgDn 翻页 · Enter / Esc 关闭'
        return ' ↑↓ 滚动 · PgUp/PgDn 翻页 · Home/End 首尾 · Enter / Esc 关闭'
    if request and request.get('preview'):
        return ' 输入搜索 · ↑↓ 选择 · Enter 只读预览 · Esc 关闭'
    if request and request.get("picker"):
        return ' 输入搜索 · ↑↓ 选择 · Enter 打开 · → 更多操作 · Ctrl+U 清空 · Esc 取消'
    back = (request or {}).get('back')
    if choosing:
        return ' ↑↓ 选择 · PgUp/PgDn 翻页 · 滚轮滚动 · Enter 确认 · Esc ' + ('返回上一级' if back else '取消')
    if back:
        return ' Enter 确认 · Esc 返回上一级'


def cancel_hint(terminal, buffer):
    if terminal._busy:
        return 'Esc 暂停 · Ctrl+C ' + ('清空输入' if buffer.text else '任务菜单')
    if terminal._request and terminal._request['kind'] != 'read':
        return 'Ctrl+C / Esc 取消'
    return 'Ctrl+C 清空输入' if buffer.text else 'Ctrl+C 退出'


class SlashCompleter:
    """Complete slash commands and Skill references at the start of an input."""

    def __init__(self, choices=None, *, skill_choices=None, menu=None):
        self._completion, _ = _completion_types()
        self.menu = menu
        self.allowed = lambda name: True
        self.choices = choices or {}
        self.skill_choices = skill_choices
        self.set_commands()

    def set_commands(self, *, rag_enabled=False):
        from .sudo import supported
        self.commands = COMMANDS
        if supported():
            self.commands += (Command("sudo", "Linux 管理员授权（30 分钟）", "[once|status|off]", ("once", "status", "off")),)
        if rag_enabled:
            from .rag.management import completions
            self.commands += completions()

    def _complete_skill(self, token):
        if self.skill_choices is None or any(char.isspace() for char in token):
            return
        labels = {"global": "全局", "workspace": "工作区", "system": "内置"}
        scope, separator, prefix = token.partition(":")
        if not separator:
            scope, prefix = None, token
        elif scope not in labels:
            return
        for name, description, _, source in self.skill_choices(scope):
            if name.startswith(prefix):
                value = f"{source}:{name}" if scope else name
                yield self._completion(value, start_position=-len(token), display_meta=f"{labels[source]} · {description}")

    def _commands(self, text):
        prefix = text[1:]
        visible = self.menu() if not prefix and self.menu else COMMON
        for command in self.commands:
            if not self.allowed(command.name):
                continue
            names = (command.name, *command.aliases) if prefix else (command.name,)
            for name in names:
                if not name.startswith(prefix) or not prefix and name not in visible:
                    continue
                yield self._completion("/" + name, start_position=-len(text),
                                       display_meta=f"{command.arguments} {command.description}".strip())

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        # Limit completions to the first input line and keep the rest of a prompt intact.
        if "\n" in document.text or document.text_after_cursor:
            return
        prompt = text.lstrip()
        if prompt.startswith("$"):
            yield from self._complete_skill(prompt[1:])
            return
        if not text.startswith("/"):
            return
        if not any(char.isspace() for char in text):
            yield from self._commands(text)
            return
        name, _, tail = text.partition(" ")
        if " " in tail or not name or not tail and not text.endswith(" "):
            return
        command = next((item for item in self.commands if name[1:] in (item.name, *item.aliases)), None)
        if command is not None and self.allowed(command.name):
            yield from self._arguments(command, tail)

    def _arguments(self, command, tail):
        choices = self.choices.get(command.name, command.choices)
        if callable(choices):
            choices = choices()
        labels = {"ask": "每次修改或运行命令前确认", "trust": "信任当前项目会话", "latest": "恢复最近的会话"}
        for choice in choices:
            value, display = choice if isinstance(choice, tuple) else (choice, None)
            if value.startswith(tail):
                yield self._completion(value, start_position=-len(tail), display=display,
                                       display_meta="" if display else labels.get(value, command.description))

    async def get_completions_async(self, document, complete_event):
        name, space, tail = document.text_before_cursor.partition(' ')
        if space and name.startswith('/') and ' ' not in tail and '\n' not in document.text and not document.text_after_cursor:
            refresh = getattr(self.choices.get(name[1:]), 'refresh_async', None)
            if refresh:
                await refresh()
        for item in self.get_completions(document, complete_event):
            yield item


def highlight_command(buffer):
    """Select the default slash command without inserting it into the draft."""
    state = buffer.complete_state
    if (state and state.completions and state.complete_index is None
            and buffer.text.startswith('/') and ' ' not in buffer.text):
        state.go_to_index(0)


def register_completion_bindings(bindings, completer):
    """Codex-style Tab completes; Enter accepts a menu choice and submits."""
    from prompt_toolkit.buffer import CompletionState
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.filters import Condition

    def candidates(buffer):
        if buffer.complete_state and buffer.complete_state.completions:
            return buffer.complete_state.completions
        return list(completer.get_completions(buffer.document, CompleteEvent(completion_requested=True)))

    def selected(buffer):
        state = buffer.complete_state
        if state and state.current_completion:
            return state.current_completion
        choices = candidates(buffer)
        return choices[0] if choices else None

    @bindings.add("tab")
    def complete(event):
        buffer = event.current_buffer
        completion = selected(buffer)
        if completion:
            buffer.apply_completion(completion)
            buffer.insert_text(" ")

    @bindings.add("escape", filter=Condition(lambda: bool(current_buffer().complete_state)))
    def dismiss(event):
        event.current_buffer.cancel_completion()

    def current_buffer():
        from prompt_toolkit.application.current import get_app
        return get_app().current_buffer

    @Condition
    def has_menu():
        return bool(candidates(current_buffer()))

    @bindings.add("down", filter=has_menu)
    @bindings.add("up", filter=has_menu)
    def select(event):
        buffer = event.current_buffer
        if not buffer.complete_state or not buffer.complete_state.completions:
            buffer.complete_state = CompletionState(buffer.document, candidates(buffer))
        highlight_command(buffer)
        state = buffer.complete_state
        direction = -1 if event.key_sequence[-1].key == "up" else 1
        if state.complete_index is None:
            index = len(state.completions) - 1 if direction < 0 else 0
        else:
            index = (state.complete_index + direction) % len(state.completions)
        state.go_to_index(index)

    @bindings.add("enter")
    def submit(event):
        buffer = event.current_buffer
        state = buffer.complete_state
        # A Skill prefix submits as typed unless the user chose a candidate.
        implicit_command = not buffer.text.endswith(" ") and not buffer.text.lstrip().startswith("$")
        if (state and state.current_completion) or implicit_command:
            completion = selected(buffer)
            if completion:
                buffer.apply_completion(completion)
        buffer.validate_and_handle()

    return has_menu


def grapheme_boundaries(text):
    """Return offsets around common user-perceived characters, including emoji."""
    boundaries = [0]
    regional_run = 0
    for index, char in enumerate(text):
        code = ord(char)
        regional = 0x1F1E6 <= code <= 0x1F1FF
        extend = (unicodedata.category(char).startswith("M")
                  or 0x1F3FB <= code <= 0x1F3FF or 0xE0020 <= code <= 0xE007F)
        previous = text[index - 1] if index else ""
        joined = (extend or char == "\u200d" or previous == "\u200d"
                  or regional and regional_run % 2 == 1 or previous == "\r" and char == "\n")
        if previous in {"\r", "\n"} and not (previous == "\r" and char == "\n"):
            joined = False
        if char in {"\r", "\n"} and not (previous == "\r" and char == "\n"):
            joined = False
        if index and not joined:
            boundaries.append(index)
        regional_run = regional_run + 1 if regional else 0
    if text:
        boundaries.append(len(text))
    return boundaries


def previous_word_start(text, cursor):
    """Ctrl+W removes a Latin word, one CJK character, or a punctuation run."""
    points = grapheme_boundaries(text)
    index = bisect_left(points, cursor) - 1
    while index >= 0 and text[points[index]:points[index + 1]].isspace():
        index -= 1
    if index < 0:
        return 0

    def kind(cluster):
        first = cluster[0]
        code = ord(first)
        if (0x3400 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF
                or 0x20000 <= code <= 0x323AF or 0x3040 <= code <= 0x30FF):
            return "cjk"
        return "word" if first.isalnum() or first == "_" else "punctuation"

    category = kind(text[points[index]:points[index + 1]])
    if category != "cjk":
        while index > 0:
            previous = text[points[index - 1]:points[index]]
            if previous.isspace() or kind(previous) != category:
                break
            index -= 1
    return points[index]


def _remove_selection(buffer, pastes):
    if buffer.selection_state is None:
        return False
    buffer.cut_selection()
    if pastes is not None:
        pastes.prune(buffer.text)
    return True


def register_editing_bindings(bindings, *, pastes=None):
    """Use common character boundaries for movement and both delete directions."""
    from prompt_toolkit.document import Document

    def remove(buffer, start, end):
        buffer.document = Document(buffer.text[:start] + buffer.text[end:], start)
        if pastes is not None:
            pastes.prune(buffer.text)

    @bindings.add("left")
    @bindings.add("c-b")
    def left(event):
        buffer = event.current_buffer
        if buffer.selection_state is not None:
            start, _ = buffer.document.selection_range()
            buffer.exit_selection()
            buffer.cursor_position = start
            return
        if pastes is not None:
            span = pastes.span_at(buffer.text, buffer.cursor_position, -1)
            if span is not None:
                buffer.cursor_position = span[0]
                return
        points = grapheme_boundaries(buffer.text)
        buffer.cursor_position = points[max(0, bisect_left(points, buffer.cursor_position) - 1)]

    @bindings.add("right")
    @bindings.add("c-f")
    def right(event):
        buffer = event.current_buffer
        if buffer.selection_state is not None:
            _, end = buffer.document.selection_range()
            buffer.exit_selection()
            buffer.cursor_position = end
            return
        if pastes is not None:
            span = pastes.span_at(buffer.text, buffer.cursor_position, 1)
            if span is not None:
                buffer.cursor_position = span[1]
                return
        points = grapheme_boundaries(buffer.text)
        buffer.cursor_position = points[min(len(points) - 1, bisect_right(points, buffer.cursor_position))]

    @bindings.add("backspace")
    def backspace(event):
        buffer = event.current_buffer
        if _remove_selection(buffer, pastes):
            return
        if buffer.cursor_position:
            if pastes is not None:
                span = pastes.span_at(buffer.text, buffer.cursor_position, -1)
                if span is not None:
                    remove(buffer, span[0], span[1])
                    return
            points = grapheme_boundaries(buffer.text)
            index = bisect_left(points, buffer.cursor_position)
            remove(buffer, points[index - 1], points[index])

    @bindings.add("delete")
    def delete(event):
        buffer = event.current_buffer
        if _remove_selection(buffer, pastes):
            return
        if buffer.cursor_position < len(buffer.text):
            if pastes is not None:
                span = pastes.span_at(buffer.text, buffer.cursor_position, 1)
                if span is not None:
                    remove(buffer, span[0], span[1])
                    return
            points = grapheme_boundaries(buffer.text)
            index = bisect_right(points, buffer.cursor_position)
            remove(buffer, points[index - 1], points[index])

    @bindings.add("c-w")
    @bindings.add("escape", "backspace")
    def delete_word(event):
        buffer = event.current_buffer
        if _remove_selection(buffer, pastes):
            return
        if buffer.cursor_position:
            if pastes is not None:
                span = pastes.span_at(buffer.text, buffer.cursor_position, -1)
                if span is not None:
                    remove(buffer, span[0], span[1])
                    return
            points = grapheme_boundaries(buffer.text)
            end = points[bisect_left(points, buffer.cursor_position)]
            remove(buffer, previous_word_start(buffer.text, end), end)


def read_plain(tty):
    line = input('miniagent > ' if tty else '')
    if line.strip() == '/paste':
        lines = []
        while True:
            line = input('... ' if tty else '')
            if line == '/end':
                return '\n'.join(lines).strip()
            lines.append(line)
    lines = []
    while line.endswith('\\'):
        lines.append(line[:-1])
        line = input('... ' if tty else '')
    return '\n'.join([*lines, line]).strip()
