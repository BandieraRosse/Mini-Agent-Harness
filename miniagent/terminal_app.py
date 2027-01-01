"""One persistent renderer; transcript scrolling never owns keyboard focus."""
import asyncio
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
from prompt_toolkit.layout.containers import ConditionalContainer
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.layout.processors import BeforeInput, ConditionalProcessor, PasswordProcessor
from prompt_toolkit.layout.screen import Char
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType, MouseModifier
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from .terminal_runtime import ensure_app, request_input
from .activity import bind_activity, footer_state
from .terminal_signals import TerminalSignals
from .compact_display import CompactMessage
from .composer import (PasteStore, handle_composer_selection_key, paste_highlight_processor,
                       pending_preview_fragments, register_composer_bindings, selection_footer)
from .input import (MenuBack, menu_hint, register_approval, TaskMenu, cancel_hint, highlight_command,
                    register_completion_bindings, register_editing_bindings, register_paging)
from .terminal_layout import (FrameState, InputTabs, TranscriptActivity, TranscriptSelection, _transcript_layout,
                              draw_transcript_bar, fold_rows, follow_frame, highlight_range, pinned_user, root_layout)
from .session_picker import register_picker_keys
from .terminal_mouse import mouse_position, wheel_direction, within_window
from .transcript import format_duration


__all__ = ["build_app", "ensure_app", "request_input"]


class UnifiedApplication(Application):
    def bind_status(self, terminal, signals, refresh_status):
        self.signals = signals
        self.refresh_status = refresh_status
        bind_activity(terminal, self.invalidate)
        if terminal.policy:
            terminal.policy.bind(self)

    async def _poll_output_size(self):
        # The default poller samples its baseline after the first sleep. A
        # resize before that sample can be missed indefinitely in an idle UI.
        # Compare with the last frame instead; signal handlers are unavailable
        # in our terminal thread.
        interval = self.terminal_size_polling_interval
        if interval is None:
            return
        try:
            while True:
                self.refresh_status()
                await asyncio.sleep(interval)
                rendered_size = self.renderer._last_size
                if rendered_size is not None and self.output.get_size() != rendered_size:
                    self._on_resize()
        finally:
            self.signals.clear()


def _composer(terminal, buffer, editing, available, secret, pastes, on_mouse_down):
    class ComposerControl(BufferControl):
        def mouse_handler(self, mouse_event):
            if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
                on_mouse_down()
            return super().mouse_handler(mouse_event)

    control = ComposerControl(buffer=buffer, lexer=terminal._input_lexer(),
                              key_bindings=ConditionalKeyBindings(editing, available),
                              # Mask only the value; adding the label first would
                              # turn the configuration prompt into stars as well.
                              input_processors=[ConditionalProcessor(PasswordProcessor(), secret),
                                  paste_highlight_processor(pastes), InputTabs(),
                                  BeforeInput(lambda: terminal._safe(
                                      (terminal._request or {}).get('label', '') + ' › '))])
    composer = Window(control, height=Dimension(min=1, max=8), always_hide_cursor=~available,
                      dont_extend_height=True, wrap_lines=True, style='class:input')
    return control, composer


def _timing_state(terminal):
    started_at = terminal.request_started or terminal._action_started_at
    step = None
    if started_at is not None and terminal._busy and terminal._approval is None:
        step = int(monotonic() - started_at)
    task = terminal.task_elapsed_seconds()
    task_int = int(task) if task is not None else None
    return step, task_int


def _timing_suffix(step, task):
    parts = []
    if step is not None and (task is None or task != step):
        parts.append(f'{step}s')
    if task is not None:
        parts.append(f'任务累计 {format_duration(task)}')
    return (' · ' + ' · '.join(parts)) if parts else ''


def _menu_window(task_menu, frame, get_rows):
    def menu_cursor():
        request = frame.menu_request()
        return Point(0, request['lines'][request['index']]) if request else Point(0, 0)

    def menu_height():
        rows = get_rows()
        return Dimension(max=max(1, rows - 11 if 'panel' in (frame.menu_request() or {}) else rows // 2))

    return Window(FormattedTextControl(task_menu.fragments, get_cursor_position=menu_cursor, show_cursor=False),
                  height=menu_height, dont_extend_height=True, wrap_lines=False, right_margins=[ScrollbarMargin()])


def _menu_pane(terminal, menu_window, frame):
    def tabs():
        return getattr((frame.menu_request() or {}).get('panel'), 'tabs', None)

    def width():
        return terminal._app.output.get_size().columns - 4

    def heading():
        request = frame.menu_request() or {}
        if usage := tabs():
            return '  ' + usage.heading(width())
        return '  ' + terminal._safe(request.get('label', ''))
    title = Window(FormattedTextControl(heading),
                   height=1, style='class:heading')
    gap = Dimension(min=0, preferred=1, max=1)
    bar = FormattedTextControl(lambda: [('', '  '), *tabs().bar(width())])
    navigation = ConditionalContainer(Window(bar, height=1, wrap_lines=False),
                                      filter=Condition(lambda: tabs() is not None))
    card = HSplit([Window(height=gap), title, navigation, menu_window, Window(height=gap)], style='class:input')
    return ConditionalContainer(card, filter=Condition(frame.choosing))


def _composer_pane(terminal, composer, activity, show_follow_control, last, get_columns, frame):
    not_choosing = ~Condition(frame.choosing)
    progress = Window(FormattedTextControl(lambda: frame.activity().fragments()),
                      height=1, wrap_lines=False)
    pending = Window(FormattedTextControl(lambda: pending_preview_fragments(terminal, get_columns())),
                     height=Dimension(max=6), dont_extend_height=True, wrap_lines=False)
    return (ConditionalContainer(progress, filter=not_choosing & Condition(lambda: bool(frame.activity().text))),
            ConditionalContainer(pending, filter=not_choosing & Condition(frame.has_pending)),
            ConditionalContainer(follow_frame(composer, activity, show_follow_control, last, terminal), filter=not_choosing))


def _cancel_request(terminal, buffer, key, pastes, task_menu, finish):
    request = terminal._request
    if terminal._busy and terminal._cancel:
        task_menu.handle_key(buffer, key == 'c-c')
        pastes.prune(buffer.text)
    elif request and request['kind'] == 'read':
        if terminal.detailed and key == 'escape':
            terminal.toggle_details()
        elif key == 'c-c' and not buffer.text:
            finish(error=EOFError())
        else:
            pastes.clear()
            buffer.reset()
            terminal._changed()
    elif request:
        if request.get('back') and key == 'escape':
            finish(error=MenuBack())
        else:
            finish(error=KeyboardInterrupt() if request['kind'] == 'ask' else None)


def _queue_hint(terminal, withdrawable, following):
    queued = f' · 已排队 {len(terminal._pending_inputs)} 条' if terminal._pending_inputs else ''
    if terminal._pending_queue.media:
        queued += f' · 待附加 {len(terminal._pending_queue.media)} 个附件'
    if withdrawable():
        queued += ' · Shift+← 撤回'
    follow_hint = ' · Enter 立即发送' if withdrawable() else (' · Enter 追加指令' if following() else '')
    return queued + follow_hint


def _bind_heartbeat(bindings, policy):
    if policy and policy.heartbeat.interval:
        @bindings.add(Keys.CPRResponse, eager=True, save_before=lambda _: False)
        def heartbeat_reply(event):
            policy.heartbeat.acknowledge(monotonic())


def build_app(terminal, styles):
    bindings = KeyBindings()
    editing = KeyBindings()
    pastes = PasteStore()
    terminal._paste_store = pastes
    register_editing_bindings(editing, pastes=pastes)
    task_menu = TaskMenu(terminal)
    following = Condition(task_menu.accepting_followups)
    ready_for_input = Condition(lambda: not terminal._busy and terminal._request is None
                                and terminal._approval is None)
    available = Condition(lambda: bool(terminal._request and
                          terminal._request['kind'] in {'read', 'ask'})) | following | ready_for_input
    secret = Condition(lambda: bool(terminal._request and terminal._request.get('secret')))
    reading = Condition(lambda: bool(terminal._request and terminal._request['kind'] == 'read')) | following | ready_for_input
    choosing = Condition(lambda: task_menu.request() is not None)
    completer = ConditionalCompleter(terminal.completer, reading)
    has_menu = register_completion_bindings(editing, completer)

    def accept(buffer):
        raw = buffer.text
        if following() or ready_for_input():
            text = pastes.expand(raw).strip()
            if not text:
                if not raw and following():
                    terminal._pending_queue.confirm()
                return True
            if text.startswith('/') and following():
                if task_menu.local_command(text):
                    pastes.clear()
                    buffer.reset()
                return True
            with terminal._lock:
                buffer.history = terminal.editor.history
                terminal.editor.history.append_string(text)
                terminal._pending_queue.enqueue_local(text, display=raw.strip(), pastes=pastes.snapshot(raw),
                                                      delay=None if following() else 0.0)
                pastes.clear()
                buffer.reset()
            return True
        if available():
            request = terminal._request
            value = pastes.expand(raw).strip() if request['kind'] == 'read' else raw.strip()
            if request['kind'] == 'read':
                terminal.editor.history.append_string(value)
            finish(value)
        return True

    # The accept handler records only user tasks, then clears the buffer before
    # Buffer's default accept path tries to append history again.
    history = terminal.editor.history if reading() else InMemoryHistory()
    buffer = Buffer(completer=completer, history=history,
                    complete_while_typing=reading,
                    multiline=reading, accept_handler=accept,
                    read_only=~available)
    withdrawable = following & Condition(lambda: terminal._pending_queue.editable()
                                         and not buffer.text and not buffer.complete_state)

    @bindings.add('s-left', filter=withdrawable, eager=True)
    def withdraw(event):
        terminal.withdraw_pending_input(buffer)

    drag = TranscriptSelection()
    control, composer = _composer(terminal, buffer, editing, available, secret, pastes, drag.clear)
    register_composer_bindings(editing, pastes,
        get_width=lambda: composer.render_info.window_width if composer.render_info else max(1, app.output.get_size().columns),
        get_prefix_width=lambda: get_cwidth(terminal._safe((terminal._request or {}).get('label', '') + ' › ')),
        reading=reading, secret=secret, has_menu=has_menu)
    user_rows, indented = set(), set()
    user_headings = []
    snapshot, rows, row_starts = [], [Point(0, 0)], [0]
    cached, fold_map, viewport_width = None, {}, 1
    selection = drag.state
    drag_task, activity = None, TranscriptActivity()
    history_generation, shown_approval = terminal._history_generation, None

    def show_follow_control():
        return terminal._scroll_line is not None or (drag.held() and activity.unseen)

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
                drag.clear()
                activity.observed = None
            fragments = terminal.fragments(width=width)
            targets, approval = terminal._fold_targets, terminal._approval
        held = drag.held()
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
            user_headings.clear()
            fold_map.update(fold_rows(fragments, targets, user_headings))
            (snapshot, selection['tabs'], selection['decorations'],
             user_rows, indented) = _transcript_layout(fragments)
            rows, row_starts = drag.wrap(fragment_list_to_text(snapshot), width, line_prefix)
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
        reserve = height > 1 and pinned_user(user_headings, heading, 0) is not None
        terminal._scroll_line = min(top, max(0, row_starts[heading] - int(reserve)))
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
            index = drag.offset(mouse_event.position)
            if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
                buffer.exit_selection()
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

        def bar_click(self, event, entry, user):
            target = entry.event if entry else user
            if event.event_type == MouseEventType.MOUSE_DOWN:
                buffer.exit_selection()
                drag.clear()
                selection['bar'] = (target, event.position)
            elif event.event_type == MouseEventType.MOUSE_UP:
                pressed, point = selection.pop('bar', (None, None))
                if point == event.position:
                    if entry and pressed is target:
                        toggle_target(target, entry.heading)
                    elif not entry and pressed == user:
                        terminal._scroll_line = row_starts[user[0]]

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
            user = pinned_user(user_headings, *info.visible_line_to_row_col[0]) if info.window_height > 1 else None
            if pinned or user:
                title = fragment_list_to_text(info.ui_content.get_line(pinned.heading)) if pinned else None
                split = draw_transcript_bar(screen, mouse_handlers, write_position, user, title)

            def handle(mouse_event):
                release = selection['dragging'] and mouse_event.event_type == MouseEventType.MOUSE_UP
                if (mouse_event.button != MouseButton.LEFT and not release
                        or self not in app.layout.walk_through_modal_area()):
                    return original(mouse_event)
                if ((pinned or user) and mouse_event.position.y == write_position.ypos
                        and not selection['dragging'] and not mouse_event.modifiers):
                    entry = pinned if mouse_event.position.x < write_position.xpos + split else None
                    return self.bar_click(mouse_event, entry, user)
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
            line = drag.lines[row]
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
        selection['end'] = drag.offset(point)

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
            if request['kind'] != 'panel':
                pastes.clear()
                buffer.reset()
            terminal._changed()
            request['event'].set()

    register_picker_keys(bindings, task_menu, finish)
    def scroll(direction):
        info = (menu_window if choosing() else body).render_info
        page = max(1, info.window_height - 1) if info else 12
        if choosing():
            move_menu(direction * page)
        else:
            scroll_by(direction * page)

    register_paging(bindings, scroll)

    @bindings.add(Keys.ScrollUp, eager=True)
    @bindings.add(Keys.ScrollDown, eager=True)
    def wheel(event):
        scroll_target = move_menu if 'panel' in (task_menu.request() or {}) else scroll_by
        scroll_target(-3 if event.key_sequence[-1].key == Keys.ScrollUp else 3)

    def drag_outside(app, position, y, released):
        """Extend a transcript selection beyond its viewport until release."""
        nonlocal drag_task
        edge = -1 if y < position.ypos else 1 if y >= position.ypos + position.height else 0
        selection['edge'] = edge
        if not edge:
            return False
        extend_edge(edge)
        if released:
            selection.update(dragging=False, edge=0)
        elif drag_task is None or drag_task.done():
            drag_task = app.create_background_task(drag_scroll())
        return True

    mouse_bindings = load_mouse_bindings()

    @bindings.add(Keys.Vt100MouseEvent, eager=True)
    @bindings.add(Keys.WindowsMouseEvent, eager=True)
    def positioned_mouse(event):
        key = event.key_sequence[-1].key
        direction = wheel_direction(key, event.data)
        over_menu = direction is not None and choosing()
        if over_menu or selection['dragging']:
            x, y, released = mouse_position(key, event)
            positions = event.app.renderer._last_screen.visible_windows_to_write_positions
        if direction is not None:
            position = positions.get(menu_window) if over_menu else None
            if position and within_window(position, x, y):
                move_menu(direction)
            else:
                scroll_by(direction)
            return None
        if selection['dragging']:
            position = positions.get(body)
            if position and drag_outside(event.app, position, y, released):
                return None
        return mouse_bindings.get_bindings_for_keys((key,))[0].handler(event)

    @bindings.add('c-home', eager=True)
    def first(event):
        terminal._scroll_line = 0

    @bindings.add('c-end', eager=True)
    def last(event=None):
        drag.clear()
        terminal._scroll_line = None

    @bindings.add('c-t', eager=True)
    def details(event):
        drag.clear()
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
    @bindings.add('escape', filter=~Condition(lambda: bool(buffer.complete_state and available())))
    def cancel(event):
        key = event.key_sequence[-1].key
        if drag.held():
            text = drag.copy()
            if text and key == 'c-c':
                from .clipboard import copy_text
                event.app.clipboard.set_text(text)
                copy_text(text, event.app.output)
            drag.clear()
            return
        if handle_composer_selection_key(event, buffer, secret=secret(), pastes=pastes):
            return
        drag.clear()
        _cancel_request(terminal, buffer, key, pastes, task_menu, finish)

    @bindings.add('c-d', eager=True)
    def eof(event):
        if available() and not buffer.text:
            finish(error=EOFError())

    def move_menu(step):
        request = task_menu.request()
        if not request:
            return
        previous = request['index']
        lines = request['lines']
        request['index'] = max(0, min(previous + step, len(lines) - 1))
        menu_window.vertical_scroll = max(0, menu_window.vertical_scroll + lines[request['index']] - lines[previous])

    task_menu.register_keys(bindings, choosing, move_menu, finish)

    approving = Condition(lambda: not task_menu.active() and terminal._approval is not None)

    register_approval(bindings, terminal, approving, lambda: shown_approval)

    signals = TerminalSignals(terminal, terminal.editor.app.output)
    frame = FrameState(terminal, task_menu, signals.activity)

    menu_window = _menu_window(task_menu, frame, lambda: app.output.get_size().rows)
    policy = terminal.policy
    _bind_heartbeat(bindings, policy)

    rendered_seconds = rendered_task_seconds = None
    countdown_active = False
    last_label = ''

    def refresh_status():
        nonlocal countdown_active, last_label
        if policy:
            policy.tick(terminal, app, buffer, finish)
        terminal.refresh_jobs()
        task_menu.refresh()
        if terminal._pending_update and not drag.held():
            terminal.show_pending_update()
        if terminal.inbox:
            terminal.inbox.preview()
        counting = terminal._pending_queue.remaining() > 0 or terminal.live_card is not None
        line = signals.tick(terminal)
        label = (None if choosing() else line, terminal.sudo.label if terminal.sudo else '', terminal.goal_provider())
        if counting or countdown_active or label != last_label:
            app.invalidate()
        last_label = label
        countdown_active = counting
        if rendered_seconds is not None or rendered_task_seconds is not None:
            step, task = _timing_state(terminal)
            if (step, task) != (rendered_seconds, rendered_task_seconds):
                app.invalidate()

    def footer():
        nonlocal rendered_seconds, rendered_task_seconds
        rendered_seconds = None
        rendered_task_seconds = None
        if policy and policy.warning:
            return policy.warning
        hint = selection_footer(drag.copy(), buffer, secret=secret(), pastes=pastes)
        if hint:
            return hint
        if hint := menu_hint(frame.menu_request() or terminal._request, frame.choosing(), frame.live_card()):
            return hint
        state = footer_state(terminal)
        rendered_seconds, rendered_task_seconds = _timing_state(terminal)
        state += _timing_suffix(rendered_seconds, rendered_task_seconds)
        queued = _queue_hint(terminal, withdrawable, following)
        return f' {state}{queued} · {cancel_hint(terminal, buffer)} · Ctrl+T 摘要/详情 · PgUp/PgDn 翻页 · Ctrl+End 跟随'

    def columns():
        return app.output.get_size().columns
    root = root_layout(terminal, body,
        _composer_pane(terminal, composer, activity, show_follow_control, last, columns, frame),
        _menu_pane(terminal, menu_window, frame), footer, columns, frame=frame)
    app = UnifiedApplication(layout=Layout(root, focused_element=control), key_bindings=bindings,
                      full_screen=True, mouse_support=True, style=Style.from_dict(styles),
                      min_redraw_interval=0.03, terminal_size_polling_interval=0.1,
                      input=terminal.editor.app.input, output=terminal.editor.app.output)
    frame.bind(app, lambda: highlight_command(buffer))
    app.bind_status(terminal, signals, refresh_status)
    terminal._input_buffer = buffer
    app.transcript_window, app.composer_window, app.menu_window = body, composer, menu_window
    app.transcript_selection, app.paste_store = selection, pastes
    return app
