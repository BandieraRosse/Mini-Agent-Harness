"""Exercise keyboard input against the actual prompt_toolkit applications."""
import os
import tempfile
import time
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.terminal_case import LiveTerminalCase


class LiveTerminalTests(LiveTerminalCase):
    def test_cpr_reply_keeps_session_open_without_editing_draft(self):
        from miniagent.lifecycle import TerminalPolicy
        with self.terminal() as env, patch.dict(os.environ, {"SSH_TTY": "test"}), \
                patch("miniagent.lifecycle.foreground_terminal", return_value=True):
            policy = env.ui.policy = TerminalPolicy(SimpleNamespace(processes=None), 1, 15, "save")
            policy.timeout = .4
            policy.heartbeat.next = 0
            output = env.ui.editor.app.output
            env.ui.draft = "unsent"
            env.ui.set_header(Path.cwd(), "deepseek", "model", save=True)
            def probe():
                env.pipe.send_text("\x1b[4;20R")
            def submit():
                time.sleep(.8)
                env.pipe.send_text("\r")
            from unittest.mock import PropertyMock
            with patch.object(type(output), "responds_to_cpr", new_callable=PropertyMock, return_value=True), \
                    patch.object(output, "ask_for_cpr", side_effect=probe) as send:
                env.send(submit)
                self.assertEqual(env.ui.read(), "unsent")
                send.assert_called_once()
            self.assertTrue(policy.heartbeat.confirmed)
            self.assertFalse(policy.expired)

    def test_idle_history_escape_preserves_mixed_draft_and_cursor(self):
        with self.terminal() as env:
            env.ui.tool("read_file", {"path": "history.py"})
            env.ui.result({"ok": True, "content": "1: past", "offset": 1})
            shown, restored = threading.Event(), threading.Event()
            draft, insertion = "修复API错误 and 文档", "测试"
            cursor = len(draft) - 3
            self.observe(env.ui, lambda app, text: shown.set() if "1: past" in text else None)

            def prompt_rendered(app, text):
                buffer = env.ui.editor.default_buffer
                if shown.is_set() and not env.ui.detailed:
                    if buffer.text == draft and buffer.cursor_position == cursor:
                        restored.set()
            original = env.ui._make_app
            def make_app():
                app = original()
                app.after_render += lambda sender: prompt_rendered(sender, '')
                return app
            env.ui._make_app = make_app

            def keys():
                env.pipe.send_text(draft + "\x1b[D" * 3 + "\x14")
                self.wait(shown)
                env.pipe.send_text("\x1b")
                self.wait(restored)
                env.pipe.send_text(insertion + "\r")
            env.send(keys)
            self.assertEqual(env.ui.read(), draft[:cursor] + insertion + draft[cursor:])
            self.assertTrue(restored.is_set())

    def test_idle_ctrl_c_exits_with_empty_draft(self):
        with self.terminal() as env:
            ready = threading.Event()
            self.observe(env.ui, lambda app, text: ready.set() if env.ui._request else None)
            def keys():
                self.wait(ready)
                env.pipe.send_text("\x03")
            env.send(keys)
            with self.assertRaises(EOFError):
                env.ui.read()
            self.assertFalse(env.ui._busy)

    def test_idle_cancel_clears_draft_and_stays_in_input(self):
        for key in ("\x03", "\x1b"):
            with self.subTest(key=repr(key)), self.terminal() as env:
                drafted, cleared = threading.Event(), threading.Event()
                def rendered(app, text):
                    if env.ui.editor.default_buffer.text == 'draft':
                        drafted.set()
                    if drafted.is_set() and not env.ui.editor.default_buffer.text:
                        cleared.set()
                self.observe(env.ui, rendered)
                def keys():
                    env.pipe.send_text('draft')
                    self.wait(drafted)
                    env.pipe.send_text(key)
                    self.wait(cleared)
                    env.pipe.send_text('next\r')
                env.send(keys)
                self.assertEqual(env.ui.read(), 'next')
                self.assertFalse(env.ui._busy)

    def test_model_escape_preserves_source_and_effort_selection(self):
        from miniagent import commands
        from miniagent.config import Config
        from miniagent.model_menu import model_menu

        with self.terminal() as env:
            config = Config()
            menu = model_menu(config, [config.model, "other-model"])
            app = SimpleNamespace(ui=env.ui, config=config, preferences=None, known_models=menu,
                                  refresh_models=lambda **kwargs: None, model_config=lambda name: config)
            steps = iter([("模型", 1, "\x1b[A\r"), ("选择模型来源", 0, "\x1b"),
                          ("模型", 0, "\x1b[B\x1b[B\r"), ("思考档位", 0, "\x1b"), ("模型", 2, "\x1b")])
            seen = []
            def rendered(sender, text):
                request = env.ui._request
                if not request or (seen and seen[-1] is request):
                    return
                sender.ttimeoutlen = sender.timeoutlen = 0.05
                seen.append(request)
                label, index, keys = next(steps)
                self.assertTrue(request["label"].startswith(label))
                self.assertEqual(request["index"], index)
                env.pipe.send_text(keys)

            self.observe(env.ui, rendered)
            self.assertIsNone(commands.model_picker(app))
            self.assertEqual(len(seen), 5)

    def test_full_input_frame_gray_and_escape_from_secret_returns(self):
        from miniagent.input import MenuBack

        with self.terminal() as env:
            env.ui.color = True
            colors = set()
            def rendered(app, text):
                screen = app.renderer.last_rendered_screen
                if not env.ui._request or colors:
                    return
                y = screen.cursor_positions[app.composer_window].y
                for row in range(y - 1, y + 2):
                    for col in range(app.output.get_size().columns):
                        cell = screen.data_buffer[row][col]
                        colors.add(app.style.get_attrs_for_style_str(cell.style).bgcolor)
                app.ttimeoutlen = app.timeoutlen = 0.05
                env.pipe.send_text("discarded\x1b")

            self.observe(env.ui, rendered)
            with self.assertRaises(MenuBack):
                env.ui.ask("API key", secret=True, back=True)
            self.assertEqual(colors, {"34373d"})
            self.assertEqual(env.ui._input_buffer.text, "")

    def test_session_picker_loads_body_only_after_typing(self):
        from unittest.mock import Mock
        from miniagent.session_picker import SessionPicker

        with self.terminal() as env:
            session = Mock(data={'id': 'current'}, directory=Path.cwd(), viewer=False)
            session.list_saved.return_value = [dict(id='abc', title='short', updated_at='')]
            session.saved_row.return_value = dict(search='body keyword')
            app = SimpleNamespace(ui=env.ui, session=session, load=Mock())
            manager = SimpleNamespace(app=app, session=session, state=lambda row: '已保存')
            picker = SessionPicker(manager, '')
            session.saved_row.assert_not_called()
            sent = []
            def rendered(sender, text):
                request = env.ui._request
                if not request or not request.get('picker'):
                    return
                if not sent:
                    sent.append('typing')
                    env.pipe.send_text('keyword')
                elif len(sent) == 1 and picker.query == 'keyword' and request['options'][0][0] == 'abc':
                    sent.append('selected')
                    env.pipe.send_text('\r')
            self.observe(env.ui, rendered)
            picker.run()
            app.load.assert_called_once_with('abc')
            session.saved_row.assert_called_once_with(Path.cwd() / 'abc.json', searchable=True)

    def test_session_picker_types_filters_and_returns_from_details(self):
        from unittest.mock import Mock
        from miniagent.session_manager import SessionManager
        from miniagent.session_picker import SessionPicker

        with self.terminal() as env, tempfile.TemporaryDirectory() as directory:
            session = Mock(data={"id": "current"}, viewer=False, directory=Path(directory).resolve())
            session.list_saved.return_value = [
                dict(id=name, title=name, search=body, updated_at="", model="model",
                     count=1, tokens=4, archived=False)
                for name, body in [("a", "alpha"), ("b", "命中")]]
            app = SimpleNamespace(ui=env.ui, session=session, load=Mock(), agent=Mock())
            app.agent.tools._allowed.return_value = False
            manager = SessionManager(app)
            manager.state = lambda row: "已保存"
            picker = SessionPicker(manager, "")
            seen = []
            def rendered(sender, text):
                sender.ttimeoutlen = sender.timeoutlen = 0.05
                request = env.ui._request
                if not request or seen and request is seen[-1]:
                    return
                seen.append(request)
                if len(seen) == 1:
                    env.pipe.send_text("x\x7f命中\x1b[C")
                elif len(seen) == 2:
                    env.pipe.send_text("\x1b")
                else:
                    env.pipe.send_text("\r")

            self.observe(env.ui, rendered)
            picker.run()
            self.assertEqual(picker.query, "命中")
            self.assertEqual(len(seen), 3)
            self.assertIn('附件 0 个', dict(seen[1]['options'])['storage'])
            app.load.assert_called_once_with("b")
            self.assertEqual(list(env.ui.editor.history.get_strings()), [])

    def test_history_browsing_stops_after_editing_recalled_text(self):
        with self.terminal() as env:
            env.ui.editor.history.append_string('older')
            env.ui.editor.history.append_string('recent')
            def rendered(app, text):
                # History loads asynchronously after the first render.
                if env.ui._input_buffer.working_index < 2:
                    app.invalidate()
                else:
                    env.pipe.send_text('\x1b[A\x1b[A\x1b[B!\x1b[A\x1b[A>\r')

            self.observe(env.ui, rendered)
            self.assertEqual(env.ui.read(), '>recent!')

    def test_slash_highlight_moves_without_replacing_prefix(self):
        with self.terminal() as env:
            env.ui.color = True
            frames = []

            def rendered(app, text):
                if len(frames) >= 2 or not env.ui._request:
                    return
                screen = app.renderer.last_rendered_screen
                cells = [cell for row in screen.data_buffer.values() for cell in row.values()
                         if 'completion.current' in cell.style]
                label = ''.join(cell.char for cell in cells)
                if ('/clear', '/resume')[len(frames)] not in label:
                    return
                attrs = [app.style.get_attrs_for_style_str(cell.style) for cell in cells]
                frames.append((env.ui._input_buffer.text, label, {(a.bgcolor, a.reverse) for a in attrs}))
                env.pipe.send_text('\x1b[B' if len(frames) == 1 else '\r')

            self.observe(env.ui, rendered)
            env.send(lambda: env.pipe.send_text('/'))
            self.assertEqual(env.ui.read(), '/resume')
            self.assertIn('清空', frames[0][1])
            self.assertIn('恢复', frames[1][1])
            for draft, _, colors in frames:
                self.assertEqual(draft, '/')
                self.assertEqual(colors, {('9adcec', False)})

    def test_picker_arrows_enter_and_escape(self):
        with self.terminal() as env:
            options = [("first", "第一个 First"), ("second", "第二个 Second")]
            env.pipe.send_text("\x1b[B\r")
            self.assertEqual(env.ui.choose("选择模型", options), "second")
            env.pipe.send_text("\x1b")
            self.assertIsNone(env.ui.choose("选择会话", options))

    def test_grouped_picker_skips_headings_and_tracks_visual_lines(self):
        with self.terminal() as env:
            options = [(str(i), f"model-{i}") for i in range(40)]
            headings = {i: f"group-{i}" for i in range(0, 40, 2)}
            reached = threading.Event()
            frames = []

            def rendered(app, text):
                request = env.ui._request
                info = app.menu_window.render_info
                if request and request.get("index") == 20 and info:
                    line = "".join(part[1] for part in info.ui_content.get_line(31))
                    frames.append((line, info.displayed_lines))
                    reached.set()

            self.observe(env.ui, rendered)

            def keys():
                env.pipe.send_text("\x1b[B" * 20)
                self.wait(reached)
                env.pipe.send_text("\x1b[A\r")

            env.send(keys)
            self.assertEqual(env.ui.choose("模型", options, headings=headings), "19")
            self.assertIn("› model-20", frames[0][0])
            self.assertIn(31, frames[0][1])

    def test_long_picker_scrolls_to_keep_keyboard_and_mouse_selection_visible(self):
        with self.terminal() as env:
            options = [(f"model-{i}", f"模型 {i}") for i in range(80)]
            frames = {}
            reached = {name: threading.Event() for name in ("initial", "arrows", "page", "wheel", "back")}
            stage = ["initial", 0]

            def rendered(app, text):
                request = env.ui._request
                name, index = stage
                if not request or request['kind'] != 'choose' or request['index'] != index:
                    return
                info = app.menu_window.render_info
                if info is None or index not in info.displayed_lines:
                    return
                frames[name] = (info.window_height, info.vertical_scroll, env.ui._scroll_line)
                reached[name].set()

            self.observe(env.ui, rendered)

            def keys():
                self.wait(reached['initial'])
                height = frames['initial'][0]
                self.assertLess(height, len(options))
                page = max(1, height - 1)
                app = env.ui._app
                for name, index, key in [('arrows', height + 1, '\x1b[B' * (height + 1)),
                                         ('page', height + 1 + page, '\x1b[6~')]:
                    stage[:] = [name, index]
                    env.pipe.send_text(key)
                    self.wait(reached[name])
                position = app.renderer._last_screen.visible_windows_to_write_positions[app.menu_window]
                stage[:] = ['wheel', height + 1 + page + 3]
                env.pipe.send_text(f'\x1b[<65;{position.xpos + 1};{position.ypos + 1}M')
                self.wait(reached['wheel'])
                stage[:] = ['back', height + 4]
                env.pipe.send_text('\x1b[5~')
                self.wait(reached['back'])
                env.pipe.send_text('\r')

            env.send(keys)
            selected = env.ui.choose('选择模型', options)
            self.assertEqual(selected, f"model-{frames['initial'][0] + 4}")
            self.assertGreater(frames['arrows'][1], frames['initial'][1])
            self.assertGreater(frames['page'][1], frames['arrows'][1])
            self.assertGreater(frames['wheel'][1], frames['page'][1])
            self.assertLess(frames['back'][1], frames['wheel'][1])
            self.assertTrue(all(frame[2] == frames['initial'][2] for frame in frames.values()))


if __name__ == "__main__":
    unittest.main()
