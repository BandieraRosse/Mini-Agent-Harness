"""Exercise keyboard input against the actual prompt_toolkit applications."""
import os
import time
import threading
from unittest.mock import patch

from tests.terminal_case import LiveTerminalCase


class TerminalSelectionTests(LiveTerminalCase):
    def test_wheel_encodings_and_layout_relative_release(self):
        from types import SimpleNamespace as NS
        from prompt_toolkit.keys import Keys
        from prompt_toolkit.mouse_events import MouseEventType
        from miniagent.terminal_mouse import mouse_position, wheel_direction

        vt = Keys.Vt100MouseEvent
        for packet in ('\x1b[M`%&', '\x1b[96;5;6M', '\x1b[<80;5;6M'):
            self.assertEqual(wheel_direction(vt, packet), -3)
        self.assertEqual(wheel_direction(vt, '\x1b[<65;5;6M'), 3)
        event = NS(data='\x1b[<0;5;6m', app=NS(renderer=NS(rows_above_layout=2)))
        self.assertIsNone(wheel_direction(vt, event.data))
        self.assertEqual(mouse_position(vt, event), (4, 3, True))
        event.data = f'LEFT;{MouseEventType.MOUSE_UP.value};4;8'
        event.app.renderer._cursor_pos = NS(y=2)
        event.app.output = NS(get_win32_screen_buffer_info=lambda: NS(dwCursorPosition=NS(Y=7)))
        self.assertEqual(mouse_position(Keys.WindowsMouseEvent, event), (4, 3, True))

    def test_mouse_copy_includes_line_end_and_preserves_wrapped_unicode(self):
        for source, reverse, last_only in (
            ('last!', False, False), ('last!', True, False), ('last!', False, True),
            ('中文🙂', False, False), ('cafe\u0301', False, False),
            ('x' * 80, False, False), ('x' * 80, True, False),
            ('x' * 78 + '终', False, False), ('x' * 85 + '终', False, False),
            ('中文' + 'x' * 74 + '\t终', False, False), ('ab\tX\n中文\tY', True, False),
            ('first\n中文🙂', False, False),
        ):
            with self.subTest(source=source, reverse=reverse, last_only=last_only), self.terminal() as env:
                ui = env.ui
                ui.stream(source)
                ui.end_stream()
                ready, copied = threading.Event(), threading.Event()
                captured = []

                def rendered(app, text):
                    ready.set()
                    if captured and app.transcript_selection['start'] is None:
                        copied.set()
                self.observe(ui, rendered)

                def keys():
                    self.wait(ready)
                    app = ui._app
                    body = app.transcript_window
                    position = app.renderer._last_screen.visible_windows_to_write_positions[body]
                    mapping = body.render_info._rowcol_to_yx
                    lines = app.transcript_selection['text'].split('\n\n', 1)[0].split('\n')
                    last_row, last_col = len(lines) - 1, len(lines[-1]) - 1
                    start_y, start_x = mapping[(last_row, last_col) if last_only else (0, 0)]
                    end_y, _ = mapping[last_row, last_col]
                    # Real terminal packets exercise screen hit testing. The
                    # right-hand blank area used to clamp to the last glyph,
                    # losing it from the exclusive selection range.
                    first = (start_x + 1, start_y + 1)
                    last = (position.xpos + position.width, end_y + 1)
                    if reverse:
                        first, last = last, first
                    env.pipe.send_text(f'\x1b[<0;{first[0]};{first[1]}M'
                                       f'\x1b[<32;{last[0]};{last[1]}M'
                                       f'\x1b[<0;{last[0]};{last[1]}m\x03')
                    self.wait(copied)
                    expected = source[-1:] if last_only else source
                    self.assertEqual(captured, [expected])
                    self.assertEqual(app.clipboard.get_data().text, expected)
                    env.pipe.send_text('draft\r')
                with patch('miniagent.clipboard.copy_text', side_effect=lambda text, output: captured.append(text)):
                    env.send(keys)
                    self.assertEqual(ui.read(), 'draft')

    def test_mouse_selection_autoscrolls_and_ctrl_c_copies_without_cancelling_input(self):
        with self.terminal() as env:
            ui = env.ui
            ui.user('用户消息')
            ui.stream('\n'.join(f'行 {i:03d} model output' for i in range(80)))
            ui.end_stream()
            ready, home, selected, copied = (threading.Event() for _ in range(4))
            captured = []

            def rendered(app, text):
                info = app.transcript_window.render_info
                ready.set()
                if info.visible_line_to_row_col[0][0] == 0:
                    home.set()
                state = app.transcript_selection
                if state['end'] is not None and state['end'] > 600:
                    selected.set()
                if captured and state['start'] is None:
                    copied.set()
            self.observe(ui, rendered)

            def keys():
                self.wait(ready)
                env.pipe.send_text('draft\x1b[1;5H')
                self.wait(home)
                app = ui._app
                position = app.renderer._last_screen.visible_windows_to_write_positions[app.transcript_window]
                x, y = position.xpos + 1, position.ypos + 1
                env.pipe.send_text(f'\x1b[<0;{x};{y}M')
                outside = position.ypos + position.height + 1
                env.pipe.send_text(f'\x1b[<32;{x};{outside}M')
                self.wait(selected)
                env.pipe.send_text(f'\x1b[<0;{x};{outside}m\x03')
                self.wait(copied)
                self.assertIn('用户消息', captured[0])
                self.assertIn('行 020', captured[0])
                self.assertEqual(app.clipboard.get_data().text, captured[0])
                env.pipe.send_text('\r')
            with patch('miniagent.clipboard.copy_text', side_effect=lambda text, output: captured.append(text)):
                env.send(keys)
                self.assertEqual(ui.read(), 'draft')

    def test_copy_during_execution_and_buttonless_release_preserve_worker(self):
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

        with self.terminal() as env:
            ui = env.ui
            ui.stream('中文 answer')
            ready, dragging, updated, selected, copied, release = (threading.Event() for _ in range(6))
            env.releases.append(release)

            def rendered(app, text):
                ready.set()
                state = app.transcript_selection
                if state['dragging']:
                    dragging.set()
                    screen = app.renderer._last_screen
                    if any('有新消息' in ''.join(cell.char for _, cell in sorted(row.items()))
                           for row in screen.data_buffer.values()):
                        updated.set()
                if state['start'] is not None and not state['dragging']:
                    selected.set()
                if app.clipboard.get_data().text and 'reconciled output' in text:
                    copied.set()
            self.observe(ui, rendered)

            def keys():
                self.wait(ready)
                app = ui._app

                def move(kind, x, button):
                    control = app.transcript_window.content
                    control.mouse_handler(MouseEvent(Point(x, 0), kind, button, frozenset()))
                    app.invalidate()

                app.loop.call_soon_threadsafe(move, MouseEventType.MOUSE_DOWN, 2, MouseButton.LEFT)
                self.wait(dragging)
                ui.reconcile_preview('reconciled output')
                self.wait(updated)
                app.loop.call_soon_threadsafe(move, MouseEventType.MOUSE_MOVE, 0, MouseButton.LEFT)
                app.loop.call_soon_threadsafe(move, MouseEventType.MOUSE_UP, 0, MouseButton.NONE)
                self.wait(selected)
                env.pipe.send_text('\x03')
                self.wait(copied)
                self.assertEqual(app.clipboard.get_data().text, '中文')
                self.assertFalse(ui._cancel_event.is_set())
                release.set()
            with patch('miniagent.clipboard.copy_text') as copy:
                env.send(keys)
                ui.run_action(lambda: self.wait(release))
                copy.assert_called_once()

    def test_goal_badge_handles_narrow_cells_controls_and_clock(self):
        from prompt_toolkit.utils import get_cwidth
        from miniagent.terminal_layout import goal_badge
        with self.terminal() as env:
            ui = env.ui
            self.assertEqual(goal_badge(ui, 80), [])
            ui.redact.add('fake-secret')
            ui.goal_provider = lambda: ('paused', 3661, '专员\n外观\tfake-secret\x1b[31m ' + '重制' * 50)
            for width in range(1, 120):
                text = ''.join(t for _, t in goal_badge(ui, width))
                self.assertEqual(get_cwidth(text), width)
                self.assertNotIn('fake-secret', text)
                self.assertNotRegex(text, r'[\t\n\x1b]')
            self.assertIn('Goal 已暂停 · 01:01:01 · 专员 外观', text)
            self.assertTrue(text.endswith('…'))

    def test_return_to_bottom_indicator_tracks_output_and_accepts_mouse_click(self):
        with self.terminal() as env:
            ui = env.ui
            ui.notice('\n'.join(f'row {i:03d}' for i in range(100)))
            ui.goal_provider = lambda: ('active', 72, '任务摘要')
            badge = []
            at_bottom, parked, unseen, returned = (threading.Event() for _ in range(4))
            target = []

            def rendered(app, text):
                screen = app.renderer._last_screen
                for y, row in screen.data_buffer.items():
                    line = ''.join(row[x].char for x in range(app.output.get_size().columns))
                    if '无新消息' in line:
                        parked.set()
                    if '有新消息' in line:
                        badge.append(line)
                        target[:] = [(next(x for x, cell in row.items() if cell.char == '↓'), y)]
                        unseen.set()
                        return
                if ui._scroll_line is None:
                    at_bottom.set()
                    if unseen.is_set():
                        returned.set()

            self.observe(ui, rendered)

            def keys():
                self.wait(at_bottom)
                env.pipe.send_text('draft\x1b[5~')
                self.wait(parked)
                ui.notice('new output')
                self.wait(unseen)
                x, y = target[0]
                env.pipe.send_text(f'\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m')
                self.wait(returned)
                env.pipe.send_text('\r')

            env.send(keys)
            self.assertEqual(ui.read(), 'draft')
            self.assertTrue(badge[-1].endswith('Goal 执行中 · 00:01:12 · 任务摘要  '), badge[-1])

    def test_paging_changes_transcript_without_moving_input_cursor(self):
        with self.terminal() as env:
            env.ui.notice('\n'.join(f'记录 {i:03d} ' + '中文API' * 30 for i in range(60)))
            draft = '修复API\nand 文档'
            position = len(draft) - 2
            stages = ['draft', 'up', 'home', 'down', 'end']
            reached = {name: threading.Event() for name in stages}
            stage, frames = ['draft'], {}

            def rendered(app, text):
                buffer = env.ui.editor.default_buffer
                if buffer.text != draft or buffer.cursor_position != position:
                    return
                name = stage[0]
                info = app.transcript_window.render_info
                screen = app.renderer._last_screen
                if info is None or screen is None:
                    return
                self.assertIs(app.layout.current_window, app.composer_window)
                self.assertFalse(info.ui_content.show_cursor)
                self.assertTrue(screen.show_cursor)
                # A repaint can occur between setting stage and consuming the key.
                if name in frames or (frames and info.vertical_scroll == frames[stages[stages.index(name) - 1]][1]):
                    return
                frames[name] = (buffer.document, info.vertical_scroll,
                                screen.cursor_positions[app.composer_window])
                reached[name].set()
            self.observe(env.ui, rendered)

            def keys():
                env.pipe.send_text('修复API\x1b\rand 文档' + '\x1b[D' * 2)
                self.wait(reached['draft'])
                for name, key in [('up', '\x1b[5~'), ('home', '\x1b[1;5H'),
                                  ('down', '\x1b[6~'), ('end', '\x1b[1;5F')]:
                    stage[0] = name
                    env.pipe.send_text(key)
                    self.wait(reached[name])
                env.pipe.send_text('测试\r')
            env.send(keys)
            self.assertEqual(env.ui.read(), draft[:position] + '测试' + draft[position:])
            self.assertLess(frames['up'][1], frames['draft'][1])
            self.assertEqual(frames['home'][1], 0)
            self.assertGreater(frames['down'][1], 0)
            self.assertEqual(frames['end'][1], frames['draft'][1])
            self.assertEqual(len({frame[2] for frame in frames.values()}), 1)

    def test_ssh_split_and_modified_page_keys(self):
        from miniagent.lifecycle import TerminalPolicy
        with self.terminal() as env, patch.dict(os.environ, SSH_TTY='test'):
            ui = env.ui
            ui.policy = TerminalPolicy(None, 0, 0, 'save')
            ui.notice('line\n' * 200)
            ready = threading.Event()
            moved = threading.Event()
            bottom = threading.Event()
            previous = None

            def rendered(app, text):
                ready.set()
                if ui._scroll_line != previous:
                    moved.set()
                if ui._scroll_line is None:
                    bottom.set()
            self.observe(ui, rendered)

            def action():
                nonlocal previous
                self.wait(ready)
                env.pipe.send_text('draft\x1b[')
                time.sleep(.6)  # Simulate an SSH packet split inside the escape sequence.
                env.pipe.send_text('5;1~')
                self.wait(moved)
                for key in ['\x1b[5;5~', '\x1b[5;1:1~\x1b[5;1:3~', '\x07u']:
                    previous = ui._scroll_line
                    self.assertIsNotNone(previous)
                    moved.clear()
                    env.pipe.send_text(key)
                    self.wait(moved)
                    self.assertLess(ui._scroll_line, previous)
                bottom.clear()
                env.pipe.send_text('\x07d\x1b[6;2~\x1b[6;1~\x1b[6~')
                self.wait(bottom)
                self.assertIsNone(ui._scroll_line)
                self.assertEqual(ui._input_buffer.text, 'draft')
            ui.run_action(action, allow_input=True)

    def test_each_page_moves_the_visible_viewport_immediately(self):
        with self.terminal() as env:
            env.ui.notice('\n'.join(f'row {i:03d}' for i in range(200)))
            names = ['initial', 'up', 'older', 'new_output', 'down', 'end', 'follow']
            reached = {name: threading.Event() for name in names}
            stage, frames = ['initial'], {}
            processed = set()

            def after_key(_):
                processed.add(stage[0])

            def rendered(app, text):
                if env.ui.editor.default_buffer.text != 'draft':
                    return
                # Redraws can happen between the sender announcing a step and
                # the UI thread actually processing that key or new notice.
                name = stage[0]
                if name in frames:
                    return
                if name == 'initial':
                    app.key_processor.after_key_press += after_key
                elif name == 'new_output':
                    if 'appended output' not in text:
                        return
                elif name not in processed:
                    return
                info = app.transcript_window.render_info
                frames[name] = (info.visible_line_to_row_col[0][0], info.window_height)
                reached[name].set()
            self.observe(env.ui, rendered)

            def keys():
                env.pipe.send_text('draft')
                self.wait(reached['initial'])
                for name, key in [('up', '\x1b[5~'), ('older', '\x1b[5~')]:
                    stage[0] = name
                    env.pipe.send_text(key)
                    self.wait(reached[name])
                stage[0] = 'new_output'
                env.ui.notice('appended output')
                self.wait(reached['new_output'])
                for name in ['down', 'end', 'follow']:
                    stage[0] = name
                    env.pipe.send_text('\x1b[6~')
                    self.wait(reached[name])
                env.pipe.send_text('\r')
            env.send(keys)
            self.assertEqual(env.ui.read(), 'draft')
            page = frames['initial'][1] - 1
            self.assertEqual(frames['up'][0], frames['initial'][0] - page)
            self.assertEqual(frames['older'][0], frames['up'][0] - page)
            self.assertEqual(frames['new_output'][0], frames['older'][0])
            self.assertEqual(frames['down'][0], frames['older'][0] + page)
            self.assertEqual(frames['end'][0], frames['down'][0] + page)
            self.assertGreater(frames['follow'][0], frames['end'][0])
            self.assertIsNone(env.ui._scroll_line)

    def test_wheel_scrolls_records_over_body_and_input_without_recalling_history(self):
        from prompt_toolkit.key_binding import KeyPress
        from prompt_toolkit.keys import Keys

        with self.terminal() as env:
            env.ui.editor.history.append_string('previous command')
            env.ui.notice('\n'.join(f'row {i:03d}' for i in range(200)))
            names = ['initial', 'body_up', 'input_up', 'input_down', 'native_up', 'native_down',
                     'x10_up', 'urxvt_down', 'ctrl_up', 'windows_down']
            reached = {name: threading.Event() for name in names}
            stage, frames = ['initial'], {}

            def rendered(app, text):
                buffer = env.ui.editor.default_buffer
                if buffer.text != 'working draft':
                    return
                self.assertEqual(buffer.cursor_position, len('working draft'))
                self.assertIs(app.layout.current_window, app.composer_window)
                info = app.transcript_window.render_info
                frames[stage[0]] = info.visible_line_to_row_col[0][0]
                reached[stage[0]].set()
            self.observe(env.ui, rendered)

            def keys():
                env.pipe.send_text('working draft')
                self.wait(reached['initial'])
                app = env.ui._app
                self.assertTrue(app.mouse_support())
                for name, window, code in [('body_up', app.transcript_window, 64),
                                           ('input_up', app.composer_window, 64),
                                           ('input_down', app.composer_window, 65)]:
                    stage[0] = name
                    position = app.renderer._last_screen.visible_windows_to_write_positions[window]
                    env.pipe.send_text(f'\x1b[<{code};{position.xpos + 1};{position.ypos + 1}M')
                    self.wait(reached[name])
                for name, key in [('native_up', Keys.ScrollUp), ('native_down', Keys.ScrollDown)]:
                    stage[0] = name
                    def feed(key=key):
                        app.key_processor.feed(KeyPress(key))
                        app.key_processor.process_keys()
                    app.loop.call_soon_threadsafe(feed)
                    self.wait(reached[name])
                for name, packet in [('x10_up', '\x1b[M`!!'), ('urxvt_down', '\x1b[97;1;1M'),
                                     ('ctrl_up', '\x1b[<80;1;1M')]:
                    stage[0] = name
                    env.pipe.send_text(packet)
                    self.wait(reached[name])
                stage[0] = 'windows_down'
                def windows_wheel():
                    app.key_processor.feed(KeyPress(Keys.WindowsMouseEvent, 'NONE;SCROLL_DOWN;0;0'))
                    app.key_processor.process_keys()
                app.loop.call_soon_threadsafe(windows_wheel)
                self.wait(reached['windows_down'])
                # Repeated Up stays at the draft start, even with history.
                env.pipe.send_text('\x1b[A\x1b[A!\x1b[B\x1b[B?\r')
            env.send(keys)
            self.assertEqual(env.ui.read(), '!working draft?')
            self.assertEqual(frames['body_up'], frames['initial'] - 3)
            self.assertEqual(frames['input_up'], frames['body_up'] - 3)
            self.assertEqual(frames['input_down'], frames['body_up'])
            self.assertEqual(frames['native_up'], frames['input_up'])
            self.assertEqual(frames['native_down'], frames['input_down'])
            self.assertEqual(frames['x10_up'], frames['native_up'])
            self.assertEqual(frames['urxvt_down'], frames['native_down'])
            self.assertEqual(frames['ctrl_up'], frames['native_up'])
            self.assertEqual(frames['windows_down'], frames['native_down'])

    def test_wheel_does_not_change_menu_selection(self):
        from prompt_toolkit.key_binding import KeyPress
        from prompt_toolkit.keys import Keys

        with self.terminal() as env:
            env.ui.notice('\n'.join(f'row {i:03d}' for i in range(200)))
            ready, scrolled = threading.Event(), threading.Event()
            initial = []

            def rendered(app, text):
                top = app.transcript_window.render_info.visible_line_to_row_col[0][0]
                if not initial:
                    initial.append(top)
                    ready.set()
                elif top < initial[0]:
                    self.assertEqual(env.ui._request['index'], 0)
                    scrolled.set()
            self.observe(env.ui, rendered)

            def keys():
                self.wait(ready)
                app = env.ui._app
                def feed():
                    app.key_processor.feed(KeyPress(Keys.ScrollUp))
                    app.key_processor.process_keys()
                app.loop.call_soon_threadsafe(feed)
                self.wait(scrolled)
                env.pipe.send_text('\x1b[B\r')
            env.send(keys)
            self.assertEqual(env.ui.choose('choose', [('first', 'First'), ('second', 'Second')]), 'second')

    def test_visual_scroll_reaches_wrapped_mixed_line_and_end_follows(self):
        with self.terminal() as env:
            command = "".join(f"段{index:04d}En|" for index in range(1800))
            env.ui.tool("run_command", {"command": command})
            env.ui.result({"ok": True, "output": "FOLLOW-OLD"})
            env.ui.toggle_details()
            names = ["initial", "home", "middle", "down", "up", "pageback", "end", "latest"]
            reached = {name: threading.Event() for name in names}
            stage, frames = ["initial"], {}

            def rendered(app, text):
                info = app.transcript_window.render_info
                screen = app.renderer._last_screen
                if info is None or screen is None:
                    return
                visible = {row: point for row, point in info.visible_line_to_row_col.items()
                           if 0 <= row < info.window_height}
                actual = "\n".join("".join(cell.char for _, cell in sorted(row.items()))
                                   for _, row in sorted(screen.data_buffer.items()))
                name = stage[0]
                if name == "latest" and "FOLLOW-LATEST" not in actual:
                    return
                frames[name] = (info.ui_content.cursor_position, visible, actual)
                reached[name].set()
            self.observe(env.ui, rendered)

            def keys():
                self.wait(reached["initial"])
                for name, key in [("home", "\x1b[1;5H"), ("middle", "\x1b[6~"),
                                  ("down", "\x1b[6~"), ("up", "\x1b[5~"),
                                  ("pageback", "\x1b[5~"), ("end", "\x1b[1;5F")]:
                    stage[0] = name
                    env.pipe.send_text(key)
                    self.wait(reached[name])
                stage[0] = "latest"
                env.ui.notice("FOLLOW-LATEST")
                self.wait(reached["latest"])
                env.pipe.send_text("\x1b")
            env.send(keys)
            env.ui.view_history()
            middle, visible, actual = frames["middle"]
            self.assertGreater(middle.x, 1000)
            self.assertTrue(visible)
            self.assertTrue(all(row == middle.y and column > 0 for row, column in visible.values()))
            self.assertIn("段", actual)
            self.assertIn("En|", actual)
            self.assertEqual(frames["down"][0].y, middle.y)
            self.assertGreater(frames["down"][0].x, middle.x)
            self.assertEqual(frames["up"][0], middle)
            self.assertLess(frames["pageback"][0].x, middle.x)
            self.assertIn("FOLLOW-LATEST", frames["latest"][2])
            self.assertIsNone(env.ui._scroll_line)
