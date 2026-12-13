"""One persistent renderer; transcript scrolling never owns keyboard focus."""
import asyncio
import threading
from time import monotonic

from prompt_toolkit import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import ConditionalCompleter
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, ConditionalKeyBindings
from prompt_toolkit.key_binding.bindings.mouse import load_mouse_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.containers import ConditionalContainer, Float, FloatContainer
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import BeforeInput, ConditionalProcessor, PasswordProcessor
from prompt_toolkit.layout.screen import Char
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType, MouseModifier
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Frame

from .compact_display import CompactMessage
from .input import register_completion_bindings, register_editing_bindings
from .terminal_layout import (InputTabs, TranscriptActivity, _copy_transcript_range, _transcript_layout,
                              draw_collapse_bar, fold_rows, follow_frame, highlight_range, wrap_transcript)


class UnifiedApplication(Application):
    async def _poll_output_size(self):
        # The default poller samples its baseline after the first sleep. A
        # resize before that sample can be missed indefinitely in an idle UI.
        # Compare with the last frame instead; signal handlers are unavailable
        # in our terminal thread.
        interval = self.terminal_size_polling_interval
        if interval is None:
            return
        while True:
            await asyncio.sleep(interval)
            self.refresh_status()
            rendered_size = self.renderer._last_size
            if rendered_size is not None and self.output.get_size() != rendered_size:
                self._on_resize()


def _composer(terminal, buffer, editing, available, secret):
    control = BufferControl(buffer=buffer, lexer=terminal._input_lexer(),
                            key_bindings=ConditionalKeyBindings(editing, available),
                            # Mask only the value; adding the label first would
                            # turn the configuration prompt into stars as well.
                            input_processors=[ConditionalProcessor(PasswordProcessor(), secret), InputTabs(),
                                BeforeInput(lambda: terminal._safe(
                                    (terminal._request or {}).get('label', '') + ' › '))])
    composer = Window(control, height=Dimension(min=1, max=8), always_hide_cursor=~available,
                      dont_extend_height=True, wrap_lines=True, style='class:input')
    return control, composer


def build_app(terminal, styles):
    bindings = KeyBindings()
    editing = KeyBindings()
    register_editing_bindings(editing)
    following = Condition(lambda: terminal._busy and terminal._accept_followups
                          and not terminal._stopping and terminal._request is None
                          and terminal._approval is None)
    ready_for_input = Condition(lambda: not terminal._busy and terminal._request is None
                                and terminal._approval is None)
    available = Condition(lambda: bool(terminal._request and
                          terminal._request['kind'] in {'read', 'ask'})) | following | ready_for_input
    secret = Condition(lambda: bool(terminal._request and terminal._request.get('secret')))
    reading = Condition(lambda: bool(terminal._request and terminal._request['kind'] == 'read')) | following | ready_for_input
    choosing = Condition(lambda: bool(terminal._request and terminal._request['kind'] == 'choose'))
    completer = ConditionalCompleter(terminal.completer, reading)
    register_completion_bindings(editing, completer)

    def accept(buffer):
        if following() or ready_for_input():
            text = buffer.text.strip()
            if not text:
                return True
            if text.startswith('/') and following():
                terminal.notice('运行中请追加任务文字；斜杠命令请在任务停止后执行。')
                return True
            with terminal._lock:
                buffer.history = terminal.editor.history
                buffer.append_to_history()
                terminal._pending_inputs.append(text)
                buffer.reset()
                terminal._changed()
            return True
        if available():
            request = terminal._request
            if request['kind'] == 'read':
                buffer.append_to_history()
            finish(buffer.text.strip())
        return True

    # The accept handler records only user tasks, then clears the buffer before
    # Buffer's default accept path tries to append history again.
    history = terminal.editor.history if reading() else InMemoryHistory()
    buffer = Buffer(completer=completer, history=history,
                    complete_while_typing=reading,
                    multiline=reading, accept_handler=accept,
                    read_only=~available)
    withdrawable = following & Condition(lambda: bool(terminal._pending_inputs)
                                         and not buffer.text and not buffer.complete_state)

    @bindings.add('s-left', filter=withdrawable, eager=True)
    def withdraw(event):
        terminal.withdraw_pending_input(buffer)

    control, composer = _composer(terminal, buffer, editing, available, secret)
    user_rows, indented = set(), set()
    snapshot, rows, row_starts = [], [Point(0, 0)], [0]
    cached, fold_map, viewport_width = None, {}, 1
    selection = {'start': None, 'end': None, 'dragging': False, 'edge': 0, 'text': '', 'tabs': [], 'decorations': []}
    drag_task, activity = None, TranscriptActivity()
    history_generation, shown_approval = terminal._history_generation, None

    def clear_selection():
        selection.update(start=None, end=None, dragging=False, edge=0, target=None)

    def holding_selection():
        return selection['dragging'] or selection['start'] != selection['end']

    def show_follow_control():
        return terminal._scroll_line is not None or (holding_selection() and activity.unseen)

    def selected_text():
        if selection['start'] is None or selection['end'] is None:
            return ''
        start, end = sorted((selection['start'], selection['end']))
        return _copy_transcript_range(selection['text'], selection['tabs'], start, end, selection['decorations'])

    def offset(point):
        lines = selection['text'].split('\n')
        y = min(max(0, point.y), len(lines) - 1)
        return sum(len(line) + 1 for line in lines[:y]) + min(max(0, point.x), len(lines[y]))

    def line_prefix(row, wrap):
        if viewport_width >= 5 and (row in indented or (wrap and (row in user_rows or row in fold_map))):
            return '  '
        return ''

    def content():
        nonlocal snapshot, rows, row_starts, cached
        nonlocal user_rows, indented, history_generation, shown_approval
        width = viewport_width
        with terminal._lock:
            if history_generation != terminal._history_generation:
                history_generation = terminal._history_generation
                clear_selection()
                activity.observed = None
            fragments = terminal.fragments(width=width)
            targets, approval = terminal._fold_targets, terminal._approval
        held = holding_selection()
        if not held and approval is not shown_approval:
            shown_approval = approval
            if approval is not None:
                terminal._scroll_line = None
        activity.observe(fragments, width, held or terminal._scroll_line is not None)
        if held and cached is not None:
            # Mouse positions and copy offsets must refer to the same snapshot.
            fragments, _, targets = cached
        if cached is None or cached[0] is not fragments or cached[1] != width:
            fold_map.clear()
            fold_map.update(fold_rows(fragments, targets))
            (snapshot, selection['tabs'], selection['decorations'],
             user_rows, indented) = _transcript_layout(fragments)
            selection['text'] = fragment_list_to_text(snapshot)
            rows, row_starts = wrap_transcript(selection['text'], width, line_prefix)
            cached = (fragments, width, targets)
        if not held:
            return snapshot
        start, end = sorted((selection['start'], selection['end']))
        return highlight_range(snapshot, start, end)

    # The transcript cursor anchors scrolling. Only the composer receives focus.
    def anchor():
        index = len(rows) - 1 if terminal._scroll_line is None else terminal._scroll_line
        return rows[min(len(rows) - 1, max(0, index))]

    def click_target(event):
        entry = fold_map.get(event.position.y)
        if event.modifiers or not entry or not entry.clickable:
            return None
        if terminal.detailed and not isinstance(entry.event, CompactMessage):
            return None
        return entry.event

    def toggle_at(event):
        target = click_target(event)
        if target is None or target is not selection.get('target'):
            return
        toggle_target(target, fold_map[event.position.y].heading)

    def toggle_target(target, heading):
        info = body.render_info
        height = info.window_height if info else 13
        top = max(0, len(rows) - height) if terminal._scroll_line is None else terminal._scroll_line
        # Keep the heading visible even when the bottom collapse link was used.
        terminal._scroll_line = min(top, row_starts[heading])
        terminal.toggle_record(target)
        activity.observed = None

    class TranscriptControl(FormattedTextControl):
        def create_content(self, width, height):
            nonlocal viewport_width
            viewport_width = max(1, width)
            return super().create_content(width, height)

        def mouse_handler(self, mouse_event):
            release = selection['dragging'] and mouse_event.event_type == MouseEventType.MOUSE_UP
            if mouse_event.button != MouseButton.LEFT and not release:
                return NotImplemented
            index = offset(mouse_event.position)
            if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
                start = selection['start'] if MouseModifier.SHIFT in mouse_event.modifiers else None
                selection['target'] = click_target(mouse_event)
                selection.update(start=index if start is None else start, end=index, dragging=True, edge=0)
            elif selection['dragging']:
                if selection['start'] != index:
                    selection['target'] = None
                selection['end'] = index
                if mouse_event.event_type == MouseEventType.MOUSE_UP:
                    selection.update(dragging=False, edge=0)
                    toggle_at(mouse_event)
            return None

    class TranscriptWindow(Window):
        def pinned_heading(self, info):
            if terminal.detailed or info.window_height < 2:
                return None
            row, col = info.visible_line_to_row_col[0]
            entry = fold_map.get(row)
            if entry and entry.event.expanded and (row > entry.heading or col):
                return entry
            return None

        def bar_click(self, event, entry):
            if event.event_type == MouseEventType.MOUSE_DOWN:
                clear_selection()
                selection['bar'] = (entry.event, event.position)
            elif event.event_type == MouseEventType.MOUSE_UP:
                target, point = selection.pop('bar', (None, None))
                if target is entry.event and point == event.position:
                    toggle_target(target, entry.heading)

        def _write_to_screen_at_index(self, screen, mouse_handlers, write_position, parent_style, erase_bg):
            super()._write_to_screen_at_index(screen, mouse_handlers, write_position, parent_style, erase_bg)
            if (not self.render_info or not self.render_info.visible_line_to_row_col
                    or write_position.width <= 0 or write_position.height <= 0):
                return
            original = mouse_handlers.mouse_handlers[write_position.ypos][write_position.xpos]
            info = self.render_info

            for y, (row, _) in info.visible_line_to_row_col.items():
                if row in user_rows:
                    line = screen.data_buffer[write_position.ypos + y]
                    for x in range(write_position.xpos, write_position.xpos + write_position.width):
                        cell = line[x]
                        if cell.char == ' ':
                            line[x] = Char(' ', 'class:user ' + cell.style)

            pinned = self.pinned_heading(info)
            if pinned:
                title = fragment_list_to_text(info.ui_content.get_line(pinned.heading))
                draw_collapse_bar(screen, mouse_handlers, write_position, title)

            def handle(mouse_event):
                release = selection['dragging'] and mouse_event.event_type == MouseEventType.MOUSE_UP
                if (mouse_event.button != MouseButton.LEFT and not release
                        or self not in app.layout.walk_through_modal_area()):
                    return original(mouse_event)
                if (pinned and mouse_event.position.y == write_position.ypos
                        and not selection['dragging'] and not mouse_event.modifiers):
                    return self.bar_click(mouse_event, pinned)
                selection.pop('bar', None)
                return self.select_at(mouse_event, write_position, original)

            mouse_handlers.set_mouse_handler_for_range(
                x_min=write_position.xpos, x_max=write_position.xpos + write_position.width,
                y_min=write_position.ypos, y_max=write_position.ypos + write_position.height,
                handler=handle)

        def select_at(self, mouse_event, write_position, original):
            info = self.render_info
            # Window normally clamps blank cells to the last character's
            # start. Selection uses exclusive end offsets, so that loses
            # the final character. Map the blank area to the row's end.
            y = min(mouse_event.position.y - write_position.ypos,
                    max(info.visible_line_to_row_col))
            row, start_col = info.visible_line_to_row_col[y]
            line = selection['text'].split('\n')[row]
            points = [(col, x) for (r, col), (sy, x) in info._rowcol_to_yx.items()
                      if r == row and sy == y + write_position.ypos]
            col, x = max(points, default=(start_col, write_position.xpos))
            end = col + 1 if col < len(line) else len(line)
            cells = get_cwidth(Char.display_mappings.get(line[col], line[col])) if col < len(line) else 0
            while end < len(line) and get_cwidth(line[end]) == 0:
                end += 1
            past_end = mouse_event.position.x >= x + cells
            at_right_edge = mouse_event.position.x >= write_position.xpos + write_position.width - 1
            if past_end or at_right_edge:
                return self.content.mouse_handler(MouseEvent(
                    Point(end, row), mouse_event.event_type, mouse_event.button, mouse_event.modifiers))
            return original(mouse_event)

        def _scroll_when_linewrapping(self, ui_content, width, height):
            # Position the viewport directly. Making a hidden cursor visible
            # otherwise consumes the first page inside the current viewport.
            bottom = max(0, len(rows) - height)
            index = bottom if terminal._scroll_line is None else min(bottom, terminal._scroll_line)
            if index == bottom:
                terminal._scroll_line = None
            point = rows[index]
            self.horizontal_scroll = 0
            self.vertical_scroll = point.y
            self.vertical_scroll_2 = index - row_starts[point.y]

    body = TranscriptWindow(TranscriptControl(content, get_cursor_position=anchor,
                                             show_cursor=False), wrap_lines=True, get_line_prefix=line_prefix)

    def scroll_by(amount):
        info = body.render_info
        height = info.window_height if info else 13
        bottom = max(0, len(rows) - height)
        position = bottom if terminal._scroll_line is None else min(bottom, terminal._scroll_line)
        position = max(0, min(bottom, position + amount))
        terminal._scroll_line = None if position == bottom else position

    def extend_edge(direction):
        scroll_by(direction * 3)
        height = body.render_info.window_height if body.render_info else 13
        bottom = max(0, len(rows) - height)
        top = bottom if terminal._scroll_line is None else terminal._scroll_line
        point = rows[min(len(rows) - 1, top if direction < 0 else top + height)]
        selection['end'] = offset(point)

    async def drag_scroll():
        while selection['dragging'] and selection['edge']:
            extend_edge(selection['edge'])
            app.invalidate()
            await asyncio.sleep(0.1)

    def finish(value=None, error=None):
        with terminal._lock:
            request = terminal._request
            if request is None:
                return
            terminal._request = None
            request['value'], request['error'] = value, error
            # Clear before waking the caller, including Buffer's working lines
            # and completions, so secret input cannot enter history afterwards.
            buffer.reset()
            terminal._changed()
            request['event'].set()

    @bindings.add('pageup', eager=True)
    @bindings.add('pagedown', eager=True)
    def scroll(event):
        info = (menu_window if choosing() else body).render_info
        page = max(1, info.window_height - 1) if info else 12
        direction = -1 if event.key_sequence[-1].key == 'pageup' else 1
        if choosing():
            move_menu(direction * page)
        else:
            scroll_by(direction * page)

    @bindings.add(Keys.ScrollUp, eager=True)
    @bindings.add(Keys.ScrollDown, eager=True)
    def wheel(event):
        # Wheel events without coordinates default to the transcript.
        scroll_by(-3 if event.key_sequence[-1].key == Keys.ScrollUp else 3)

    mouse_bindings = load_mouse_bindings()

    @bindings.add(Keys.Vt100MouseEvent, eager=True)
    @bindings.add(Keys.WindowsMouseEvent, eager=True)
    def positioned_mouse(event):
        nonlocal drag_task
        key = event.key_sequence[-1].key
        direction = None
        if key == Keys.WindowsMouseEvent:
            event_type = event.data.split(';')[1]
            if event_type == MouseEventType.SCROLL_UP.value:
                direction = -3
            elif event_type == MouseEventType.SCROLL_DOWN.value:
                direction = 3
        else:
            # Wheel buttons 64/65, with Shift/Alt/Ctrl bits removed. Support
            # X10, urxvt and SGR packets; their coordinate encodings differ.
            data = event.data[2:]
            if data.startswith('M'):
                button = ord(data[1]) - 32
            else:
                button = int(data.lstrip('<').split(';')[0])
                if not data.startswith('<'):
                    button -= 32
            button &= ~28
            if button in {64, 65} and (data.startswith('M') or data.endswith('M')):
                direction = -3 if button == 64 else 3
        over_menu = direction is not None and choosing()
        if over_menu or selection['dragging']:
            data = event.data[2:]
            if key == Keys.WindowsMouseEvent:
                pieces = event.data.split(';')
                x, y = int(pieces[2]), int(pieces[3])
                released = pieces[1] == MouseEventType.MOUSE_UP.value
                output = event.app.output
                if hasattr(output, 'get_win32_screen_buffer_info'):
                    screen_info = output.get_win32_screen_buffer_info()
                    y -= screen_info.dwCursorPosition.Y - event.app.renderer._cursor_pos.y
            elif data.startswith('M'):
                button, x, y = (ord(c) - 32 for c in data[1:])
                released = button & 3 == 3
            else:
                button, x, y = map(int, data.lstrip('<')[:-1].split(';'))
                released = data.endswith('m') or (not data.startswith('<') and button & 3 == 3)
            if key == Keys.Vt100MouseEvent:
                x -= 1
                y -= 1 + event.app.renderer.rows_above_layout
            positions = event.app.renderer._last_screen.visible_windows_to_write_positions
        if direction is not None:
            position = positions.get(menu_window) if over_menu else None
            if (position and position.xpos <= x < position.xpos + position.width
                    and position.ypos <= y < position.ypos + position.height):
                move_menu(direction)
            else:
                scroll_by(direction)
            return None
        # Continue a transcript drag beyond its viewport to extend the selection.
        if selection['dragging']:
            position = positions.get(body)
            if position:
                edge = -1 if y < position.ypos else 1 if y >= position.ypos + position.height else 0
                selection['edge'] = edge
                if edge:
                    extend_edge(edge)
                    if released:
                        selection.update(dragging=False, edge=0)
                    elif drag_task is None or drag_task.done():
                        drag_task = event.app.create_background_task(drag_scroll())
                    return None
        return mouse_bindings.get_bindings_for_keys((key,))[0].handler(event)

    @bindings.add('c-home', eager=True)
    def first(event):
        terminal._scroll_line = 0

    @bindings.add('c-end', eager=True)
    def last(event=None):
        clear_selection()
        terminal._scroll_line = None

    @bindings.add('c-t', eager=True)
    def details(event):
        clear_selection()
        terminal.toggle_details()
        activity.observed = None

    @bindings.add('escape', 'enter', filter=reading, eager=True)
    @bindings.add('c-j', filter=reading, eager=True)
    def newline(event):
        buffer.insert_text('\n')

    @bindings.add('c-j', filter=available & ~reading, eager=True)
    def submit_configuration(event):
        buffer.validate_and_handle()

    @bindings.add('c-c', eager=True)
    @bindings.add('escape')
    def cancel(event):
        if holding_selection():
            text = selected_text()
            if text and event.key_sequence[-1].key == 'c-c':
                from .clipboard import copy_text
                event.app.clipboard.set_text(text)
                copy_text(text, event.app.output)
            clear_selection()
            return
        clear_selection()
        if terminal._busy and terminal._cancel:
            terminal._cancel()
        elif terminal._request and terminal._request['kind'] == 'read' and terminal.detailed and event.key_sequence[-1].key == 'escape':
            terminal.toggle_details()
        elif terminal._request and terminal._request['kind'] == 'read':
            if event.key_sequence[-1].key == 'c-c' and not buffer.text:
                finish(error=EOFError())
            else:
                buffer.reset()
                terminal._changed()
        elif terminal._request:
            finish(error=KeyboardInterrupt() if terminal._request['kind'] in {'read', 'ask'} else None)

    @bindings.add('c-d', eager=True)
    def eof(event):
        if available() and not buffer.text:
            finish(error=EOFError())

    def move_menu(step):
        request = terminal._request
        previous = request['index']
        request['index'] = max(0, min(previous + step, len(request['options']) - 1))
        menu_window.vertical_scroll = max(0, menu_window.vertical_scroll + request['index'] - previous)

    @bindings.add('up', filter=choosing, eager=True)
    @bindings.add('down', filter=choosing, eager=True)
    def select(event):
        request = terminal._request
        step = -1 if event.key_sequence[-1].key == 'up' else 1
        request['index'] = (request['index'] + step) % len(request['options'])

    @bindings.add('enter', filter=choosing, eager=True)
    def choose(event):
        request = terminal._request
        finish(request['options'][request['index']][0])

    approving = Condition(lambda: terminal._approval is not None)

    @bindings.add('y', filter=approving, eager=True)
    @bindings.add('Y', filter=approving, eager=True)
    @bindings.add('n', filter=approving, eager=True)
    @bindings.add('N', filter=approving, eager=True)
    @bindings.add('a', filter=approving, eager=True)
    @bindings.add('A', filter=approving, eager=True)
    def approve(event):
        with terminal._lock:
            pending = terminal._approval
            if pending is None or pending is not shown_approval:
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

    def menu():
        request = terminal._request
        if not request or request['kind'] != 'choose':
            return ''
        return terminal._safe('\n'.join(
            ('› ' if index == request['index'] else '  ') + label
            for index, (_, label) in enumerate(request['options'])))

    def menu_cursor():
        return Point(0, terminal._request['index']) if choosing() else Point(0, 0)

    menu_window = Window(FormattedTextControl(menu, get_cursor_position=menu_cursor, show_cursor=False),
                         height=lambda: Dimension(max=max(1, app.output.get_size().rows // 2)),
                         dont_extend_height=True, wrap_lines=False, right_margins=[ScrollbarMargin()])

    rendered_seconds = None

    def elapsed_seconds():
        started_at = terminal.request_started or terminal._action_started_at
        if started_at is None or not terminal._busy or terminal._approval is not None:
            return None
        return int(monotonic() - started_at)

    def refresh_status():
        terminal.refresh_jobs()
        if rendered_seconds is not None:
            seconds = elapsed_seconds()
            if seconds is not None and seconds != rendered_seconds:
                app.invalidate()

    def footer():
        nonlocal rendered_seconds
        rendered_seconds = None
        selected = selected_text()
        if selected:
            return f' 已选中 {len(selected)} 字符 · Ctrl+C 复制并取消选择 · Esc 取消选择 · PgUp/PgDn 跨页'
        if choosing():
            return ' ↑↓ 选择 · PgUp/PgDn 翻页 · 滚轮滚动 · Enter 确认 · Esc 取消'
        if terminal._stopping:
            state = '正在停止…'
        elif terminal._approval:
            state = '等待审批'
        elif terminal._busy and terminal.thinking:
            state = '模型正在思考'
        elif terminal._busy and terminal.streaming:
            state = '正在接收正文'
        elif terminal._busy:
            tool = terminal.current_tool
            state = '正在等待后台任务' if tool and tool.name == 'poll_command' else (
                '正在执行工具' if tool else '正在请求模型')
        else:
            state = '等待输入'
        rendered_seconds = elapsed_seconds()
        if rendered_seconds is not None:
            state += f' · {rendered_seconds}s'
        cancel_hint = ('Ctrl+C / Esc 中断' if terminal._busy else
                       'Ctrl+C / Esc 取消' if terminal._request and terminal._request['kind'] != 'read' else
                       'Ctrl+C 清空输入' if buffer.text else 'Ctrl+C 退出')
        queued = f' · 已排队 {len(terminal._pending_inputs)} 条' if terminal._pending_inputs else ''
        if withdrawable():
            queued += ' · Shift+← 撤回'
        follow_hint = ' · Enter 追加指令' if following() else ''
        return f' {state}{queued}{follow_hint} · {cancel_hint} · Ctrl+T 摘要/详情 · PgUp/PgDn 翻页 · Ctrl+End 跟随'

    root = FloatContainer(HSplit([
        ConditionalContainer(Window(FormattedTextControl(terminal.header), height=Dimension(max=4),
                                    dont_extend_height=True, wrap_lines=True),
                             filter=Condition(lambda: terminal._header is not None)),
        body,
        ConditionalContainer(Window(FormattedTextControl(
            lambda: terminal._safe((terminal._request or {}).get('label', ''))), height=1), filter=choosing),
        ConditionalContainer(menu_window, filter=choosing),
        ConditionalContainer(follow_frame(Frame(composer), activity, show_follow_control, last), filter=~choosing),
        Window(FormattedTextControl(terminal.statistics), dont_extend_height=True,
               wrap_lines=True, style='class:stats'),
        Window(FormattedTextControl(footer), height=1, style='class:toolbar'),
    ]), floats=[Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=9))])
    app = UnifiedApplication(layout=Layout(root, focused_element=control), key_bindings=bindings,
                      full_screen=True, mouse_support=True, style=Style.from_dict(styles),
                      min_redraw_interval=0.03,
                      input=terminal.editor.app.input, output=terminal.editor.app.output)

    app.refresh_status = refresh_status
    terminal._input_buffer = buffer
    app.transcript_window = body
    app.composer_window = composer
    app.menu_window = menu_window
    app.transcript_selection = selection
    return app


def ensure_app(terminal, styles):
    if terminal._ui_thread is not None:
        if terminal._ui_error:
            raise terminal._ui_error
        if terminal._closed:
            raise EOFError()
        return
    terminal._app = terminal._make_app()
    terminal.editor.app = terminal._app
    terminal.editor.default_buffer = terminal._input_buffer

    def run():
        try:
            terminal._app.run(pre_run=terminal._ui_ready.set, handle_sigint=False,
                              set_exception_handler=False)
        except BaseException as error:
            terminal._ui_error = error
        finally:
            terminal._closed = True
            terminal._ui_ready.set()
            with terminal._lock:
                if terminal._request:
                    terminal._request['error'] = terminal._ui_error or EOFError()
                    terminal._request['event'].set()
                if terminal._cancel:
                    terminal._cancel()

    terminal._ui_thread = threading.Thread(target=run, name='miniagent-terminal', daemon=True)
    terminal._ui_thread.start()
    terminal._ui_ready.wait()
    if terminal._ui_error:
        raise terminal._ui_error


def request_input(terminal, styles, kind, label='', **kwargs):
    request = dict(kind=kind, label=label, event=threading.Event(), error=None, value=None, **kwargs)
    def prepare():
        with terminal._lock:
            if kind == 'read' and terminal._pending_inputs:
                request['value'] = terminal._pending_inputs.pop(0)
                request['event'].set()
                terminal._changed()
                return
            terminal._input_buffer.history = terminal.editor.history if kind == 'read' else InMemoryHistory()
            if kind != 'read':
                terminal._input_buffer.reset()
            terminal._request = request
            terminal._changed()
    if terminal._ui_thread is None:
        terminal._request = request
        ensure_app(terminal, styles)
    else:
        ensure_app(terminal, styles)
        terminal._app.loop.call_soon_threadsafe(prepare)
    while not request['event'].wait(0.1):
        if terminal._closed:
            raise terminal._ui_error or EOFError()
    if request['error'] is not None:
        raise request['error']
    return request['value']
