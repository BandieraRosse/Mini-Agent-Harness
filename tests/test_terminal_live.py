"""Exercise keyboard input against the actual prompt_toolkit applications."""
import contextlib
import importlib.util
import io
import os
import time
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from miniagent.security import Redactor
from miniagent.tool_errors import tool_failure
from miniagent.ui import Terminal


@unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
class LiveTerminalTests(unittest.TestCase):
    def test_transcript_margin_groups_tabs_and_copy_after_restore(self):
        from miniagent.terminal_layout import _copy_transcript_range, _transcript_layout, InputTabs
        task = '中文\t\te\u0301\t😀\tX\nnext'
        terminal = Terminal(Redactor(), plain=True)
        terminal.editor = object()
        def call(name):
            return {'id': name, 'function': {'name': 'read_file', 'arguments': '{}'}}
        terminal.restore([{'role': 'user', 'content': task},
                          {'role': 'assistant', 'tool_calls': [call('1'), call('2')]},
                          {'role': 'assistant', 'tool_calls': [call('3')]},
                          {'role': 'assistant', 'content': '```\na\tb\n```'}])
        snapshot, tabs, decorations, rows, indented = _transcript_layout(terminal.fragments())
        self.assertEqual(rows, {0, 1, 2, 3})
        self.assertEqual(indented, {2})
        shown = ''.join(text for _, text in snapshot)
        self.assertIn('› 中文        e\u0301   😀  X', shown)
        self.assertEqual(shown.count('────────────'), 1)
        copied = _copy_transcript_range(shown, tabs, 0, len(shown), decorations)
        self.assertTrue(copied.startswith('› ' + task))
        self.assertNotIn('──', copied)
        self.assertIn('a\tb', copied)
        transformed = InputTabs().apply_transformation(SimpleNamespace(fragments=[('', '中\tX')]))
        self.assertEqual(transformed.fragments, [('', '中  X')])
        self.assertEqual(transformed.source_to_display(2), 3)
        self.assertEqual(transformed.display_to_source(2), 1)

    def test_user_band_fills_three_rows_and_wraps_at_body_indent(self):
        from prompt_toolkit.data_structures import Size
        for width in (40, 80, 120):
            with self.subTest(width=width), self.terminal() as env:
                env.ui.editor.app.output.get_size = lambda: Size(rows=24, columns=width)
                env.ui.user('hello')
                env.ui.user('x' * (width + 2))
                ready = threading.Event()
                def rendered(app, text):
                    screen = app.renderer.last_rendered_screen
                    lines = screen.data_buffer
                    for y in range(7):
                        self.assertIn('class:user', lines[y][width - 1].style)
                    self.assertEqual(lines[1][0].char, '›')
                    self.assertEqual(lines[5][2].char, 'x')
                    self.assertEqual(lines[5][1].char, ' ')
                    ready.set()
                self.observe(env.ui, rendered)
                env.ui.run_action(lambda: self.wait(ready))

    def test_paste_keeps_tabs_and_diff_uses_source_tab_stops(self):
        from miniagent.terminal_layout import _expand_transcript_tabs, _copy_transcript_range
        with self.terminal() as env:
            env.pipe.send_text('\x1b[200~中\tX\nA\tB\x1b[201~\r')
            self.assertEqual(env.ui.read(), '中\tX\nA\tB')
            env.ui.tool('apply_patch', {'patch': '+\tnew\n-\told'})
            env.ui.result({'ok': True})
            env.ui.toggle_details()
            expanded, tabs = _expand_transcript_tabs(env.ui.fragments())
            text = ''.join(value for _, value in expanded)
            self.assertIn('    +    new\n    -    old', text)
            self.assertIn('+\tnew', _copy_transcript_range(text, tabs, 0, len(text)))

    def test_transcript_tabs_align_by_cell_width_and_copy_as_tabs(self):
        from miniagent.terminal_layout import _copy_transcript_range, _expand_transcript_tabs

        fragments = [('class:heading', 'ab'), ('', '\tX\n中'), ('class:path', '文\tY')]
        expanded, tabs = _expand_transcript_tabs(fragments)
        self.assertEqual(expanded, [('class:heading', 'ab'), ('', '  X\n中'), ('class:path', '文    Y')])
        text = ''.join(value for _, value in expanded)
        self.assertEqual(_copy_transcript_range(text, tabs, 0, len(text)), 'ab\tX\n中文\tY')
        self.assertEqual(_copy_transcript_range(text, tabs, 3, 5), ' X')

    @contextlib.contextmanager
    def terminal(self, timeout=6):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        # asyncio logs callback failures without propagating them to unittest.
        with (
            self.assertNoLogs("asyncio", level="ERROR"),
            create_pipe_input() as pipe,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            def factory(**kwargs):
                return PromptSession(input=pipe, output=DummyOutput(), **kwargs)

            with patch("sys.stdin.isatty", return_value=True), patch("prompt_toolkit.PromptSession", side_effect=factory):
                terminal = Terminal(Redactor(), approval='ask')
            senders, failures, releases = [], [], []
            expired = threading.Event()

            def release_waiters():
                for event in releases:
                    event.set()

            def unblock():
                release_waiters()
                pipe.close()

            def expire():
                expired.set()
                unblock()

            def send(function):
                def execute():
                    try:
                        function()
                    except BaseException as error:
                        failures.append(error)
                        unblock()
                thread = threading.Thread(target=execute, daemon=True)
                senders.append(thread)
                thread.start()

            timer = threading.Timer(timeout, expire)
            timer.daemon = True
            timer.start()
            try:
                yield SimpleNamespace(ui=terminal, pipe=pipe, send=send,
                                      releases=releases, output=output)
            finally:
                timer.cancel()
                # Win32 pipe.close() signals EOF and can queue another input callback.
                release_waiters()
                terminal.close()
                for thread in senders:
                    thread.join(timeout=1)
                self.assertFalse(any(thread.is_alive() for thread in senders), "keyboard sender did not stop")
                self.assertFalse(expired.is_set(), "terminal interaction exceeded the watchdog timeout")
                if failures:
                    raise failures[0]

    def observe(self, terminal, callback):
        """Inspect the control that the running application actually rendered."""
        original = terminal._make_app

        def make_app(*args, **kwargs):
            app = original(*args, **kwargs)

            def after_render(sender):
                content = sender.transcript_window.render_info.ui_content
                text = "\n".join("".join(part[1] for part in content.get_line(index))
                                 for index in range(content.line_count))
                callback(sender, text)
            app.after_render += after_render
            return app

        terminal._make_app = make_app

    def wait(self, event):
        self.assertTrue(event.wait(3), "expected terminal state was not reached")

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

    def test_click_fold_and_collapse_without_losing_draft(self):
        with self.terminal() as env:
            ui = env.ui
            ui.user('运行')
            ui.tool('run_command', {'command': 'test'})
            ui.result({'ok': True, 'output': 'hidden-line\ntwo\nthree\nfour'})
            ui.tool('run_command', {'command': 'other'})
            ui.result({'ok': True, 'output': 'other-hidden\nb\nc\nd'})
            ready, expanded, collapsed = [threading.Event() for _ in range(3)]

            def inspect(app, text):
                self.assertNotIn('other-hidden', text)
                if 'hidden-line' in text:
                    expanded.set()
                elif expanded.is_set():
                    collapsed.set()
                elif '已折叠' in text:
                    ready.set()

            def click(needle):
                app = ui._app
                lines = app.transcript_selection['text'].splitlines()
                row = next(i for i, line in enumerate(lines) if needle in line)
                y, x = app.transcript_window.render_info._rowcol_to_yx[row, 2]
                env.pipe.send_text(f'\x1b[<0;{x+1};{y+1}M\x1b[<0;{x+1};{y+1}m')

            def keys():
                self.wait(ready)
                env.pipe.send_text('draft')
                click('three')
                self.wait(expanded)
                click('• Run')
                self.wait(collapsed)
                env.pipe.send_text('\r')

            self.observe(ui, inspect)
            env.send(keys)
            self.assertEqual(ui.read(), 'draft')

    def test_click_compaction_title_then_toggle_one_message(self):
        from prompt_toolkit.data_structures import Size
        from miniagent.compact_display import CompactRecord
        with self.terminal() as env:
            ui = env.ui
            ui.editor.app.output.get_size = lambda: Size(rows=45, columns=110)
            report = CompactRecord(4000, 20000, 20000, True)
            ui.compaction(report, stats={"user": (1, 5)}, index=[[1, "用户", 5, "preview"]],
                          details={1: "expanded-body"}, after=500)
            ready, opened, expanded, closed = [threading.Event() for _ in range(4)]

            def inspect(app, text):
                if "expanded-body" in text:
                    expanded.set()
                elif expanded.is_set():
                    closed.set()
                elif "preview" in text and "近期原文预算" in text:
                    opened.set()
                elif "上下文已压缩" in text:
                    ready.set()

            def click(needle):
                app = ui._app
                lines = app.transcript_selection["text"].splitlines()
                row = next(i for i, line in enumerate(lines) if needle in line)
                y, x = app.transcript_window.render_info._rowcol_to_yx[row, lines[row].index(needle)]
                env.pipe.send_text(f'\x1b[<0;{x+1};{y+1}M\x1b[<0;{x+1};{y+1}m')

            def keys():
                self.wait(ready)
                click("上下文已压缩")
                self.wait(opened)
                click("preview")
                self.wait(expanded)
                click("preview")
                self.wait(closed)
                env.pipe.send_text("done\r")

            self.observe(ui, inspect)
            env.send(keys)
            self.assertEqual(ui.read(), "done")

    def test_wrapped_tool_heading_keeps_status_column_clear(self):
        from prompt_toolkit.data_structures import Size
        with self.terminal() as env:
            env.ui.editor.app.output.get_size = lambda: Size(rows=24, columns=40)
            env.ui.tool('run_command', {'command': 'python very_long_name.py'})
            env.ui.result({'ok': True, 'exit_code': 0, 'output': 'a\nb\nc\nd'}, elapsed=1.2)
            ready = threading.Event()

            def inspect(app, text):
                lines = app.renderer.last_rendered_screen.data_buffer
                self.assertEqual(lines[0][0].char, '•')
                self.assertIn('class:tool.success', lines[0][0].style)
                y, _ = app.transcript_window.render_info._rowcol_to_yx[0, text.index('已折叠')]
                self.assertGreater(y, 0)
                for row in range(1, y + 1):
                    self.assertEqual(lines[row][0].char + lines[row][1].char, '  ')
                ready.set()

            self.observe(env.ui, inspect)
            env.ui.run_action(lambda: self.wait(ready))

    def test_scrolled_detail_has_clickable_pinned_heading(self):
        with self.terminal() as env:
            ui = env.ui
            ui.tool('run_command', {'command': 'long-job'})
            ui.result({'ok': True, 'output': '\n'.join(f'line-{i}' for i in range(100))})
            ui.toggle_record(ui.events[0])
            ui._scroll_line = 0
            ready, pinned, collapsed = [threading.Event() for _ in range(3)]

            def inspect(app, text):
                line = app.renderer.last_rendered_screen.data_buffer[0]
                shown = ''.join(line[x].char for x in range(60))
                if '• Run long-job' in shown and 'line-0' in text:
                    ready.set()
                if '收起 · Run long-job' in shown:
                    self.assertNotIn('收起 · Run', text)
                    pinned.set()
                if '97 行已折叠' in text:
                    self.assertIn('• Run long-job', shown)
                    collapsed.set()

            def keys():
                self.wait(ready)
                env.pipe.send_text('\x1b[6~')
                self.wait(pinned)
                env.pipe.send_text('draft\x1b[<0;45;1M\x1b[<0;45;1m')
                self.wait(collapsed)
                env.pipe.send_text('\r')

            self.observe(ui, inspect)
            env.send(keys)
            self.assertEqual(ui.read(), 'draft')

    def test_pinned_user_tracks_scrolling_and_jumps_without_changing_draft(self):
        with self.terminal() as env:
            ui = env.ui
            ui.user('第一轮')
            ui.notice('\n'.join(str(i) for i in range(12)))
            ui.user('第二轮\n继续处理')
            ui.notice('\n'.join(str(i) for i in range(100)))
            ui._scroll_line = 4
            first, second, jumped = [threading.Event() for _ in range(3)]

            def inspect(app, text):
                line = app.renderer.last_rendered_screen.data_buffer[0]
                shown = ''.join(line[x].char for x in range(60))
                self.assertNotIn('↑ ›', text)
                if '↑ › 第一轮' in shown:
                    first.set()
                if '↑ › 第二轮 继续处理' in shown:
                    second.set()
                if shown.startswith('› 第二轮'):
                    jumped.set()

            def keys():
                self.wait(first)
                env.pipe.send_text('draft\x1b[6~')
                self.wait(second)
                env.pipe.send_text('\x1b[<0;35;1M\x1b[<0;35;1m')
                self.wait(jumped)
                env.pipe.send_text('\r')

            self.observe(ui, inspect)
            env.send(keys)
            self.assertEqual(ui.read(), 'draft')

    def test_pinned_collapse_and_user_jump_have_separate_targets(self):
        with self.terminal() as env:
            ui = env.ui
            ui.user('review')
            ui.tool('run_command', {'command': 'long-job'})
            ui.result({'ok': True, 'output': '\n'.join(str(i) for i in range(100))})
            ui.toggle_record(ui.events[-1])
            ui.notice('\n'.join(str(i) for i in range(60)))
            ui._scroll_line = 20
            pinned, collapsed, jumped = [threading.Event() for _ in range(3)]

            def inspect(app, text):
                screen = app.renderer.last_rendered_screen.data_buffer
                top, below = [''.join(screen[y][x].char for x in range(60)) for y in (0, 1)]
                if '↑ › review' in top and '收起' in top:
                    pinned.set()
                if '↑ › review' in top and 'Run long-job' in below and '已折叠' in text:
                    collapsed.set()
                if top.startswith('› review'):
                    jumped.set()

            def keys():
                self.wait(pinned)
                env.pipe.send_text('\x1b[<0;4;1M\x1b[<0;4;1m')
                self.wait(collapsed)
                env.pipe.send_text('\x1b[<0;24;1M\x1b[<0;24;1m')
                self.wait(jumped)
                env.pipe.send_text('done\r')

            self.observe(ui, inspect)
            env.send(keys)
            self.assertEqual(ui.read(), 'done')

    def test_model_reply_pins_collapses_and_reopens(self):
        with self.terminal() as env:
            ui = env.ui
            ui.user('review')
            ui.stream('# Details\n' + '\n'.join(f'line {i}' for i in range(100)))
            ui.end_stream()
            ui.notice('after\n' * 50)
            ui._scroll_line = 20
            pinned, folded, reopened = [threading.Event() for _ in range(3)]

            def inspect(app, text):
                line = app.renderer.last_rendered_screen.data_buffer[0]
                top = ''.join(line[x].char for x in range(60))
                if '↑ › review' in top and '收起' in top:
                    pinned.set()
                if '已折叠' in text and 'line 99' not in text:
                    folded.set()
                if folded.is_set() and 'line 99' in text:
                    reopened.set()

            def keys():
                self.wait(pinned)
                env.pipe.send_text('draft\x1b[<0;4;1M\x1b[<0;4;1m')
                self.wait(folded)
                env.pipe.send_text('\x1b[<0;4;2M\x1b[<0;4;2m')
                self.wait(reopened)
                env.pipe.send_text('\r')

            self.observe(ui, inspect)
            env.send(keys)
            self.assertEqual(ui.read(), 'draft')

    def test_session_status_fits_long_unicode_fields_on_one_line(self):
        from prompt_toolkit.utils import get_cwidth
        with self.terminal() as env:
            ui = env.ui
            ui.set_header('/tmp/项目目录', 'provider', 'model', save=True, session_title='中文标题\n' * 30)
            self.assertEqual(len(dict(ui.session_status(500))['class:session-title']), 20)
            for width in (24, 40, 80, 120):
                status = ''.join(value for _, value in ui.session_status(width))
                self.assertLessEqual(get_cwidth(status), width)
                self.assertNotIn('\n', status)
                self.assertIn('ask', status)
                if width >= 80:
                    self.assertIn('provider/model · 项目目录 · 中文标题', status)
                    self.assertIn('…', status)

    def test_header_updates_in_place_after_slash_commands(self):
        from miniagent.cli import main

        with self.terminal() as env, tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            initial, switched, updated, cleared = [threading.Event() for _ in range(4)]
            url_prompt, provider_changed = threading.Event(), threading.Event()

            def capture(app, text):
                request = env.ui._request
                if request and request['kind'] == 'ask' and '兼容 API 地址' in request['label']:
                    url_prompt.set()
                screen = app.renderer.last_rendered_screen
                if screen is None or not request or request['kind'] != 'read':
                    return
                lines = [''.join(cell.char for _, cell in sorted(screen.data_buffer[y].items()))
                         for y in range(screen.height)]
                stats = next((i for i, line in enumerate(lines) if line.startswith('上下文')), None)
                if not stats or '保存: 关闭' not in lines[stats - 1]:
                    return
                status = lines[stats - 1]
                if 'deepseek/model-before' in status and '权限: ask' in status:
                    self.assertIn('MiniAgent', lines[0])
                    self.assertIn(workspace.name, status)
                    self.assertIn('新会话', status)
                    initial.set()
                if 'deepseek/model-after' in status and '权限: ask' in status and '已切换模型' in text:
                    self.assertNotIn('MiniAgent', lines[0])
                    switched.set()
                if 'deepseek/model-after' in status and '权限: read-only' in status:
                    if '已切换模型' in text:
                        updated.set()
                    if '已新建内存会话' in text and '已切换模型' not in text:
                        cleared.set()
                if 'openai/' in status and '权限: read-only' in status and '已切换来源' in text:
                    provider_changed.set()

            self.observe(env.ui, capture)

            def keys():
                self.wait(initial)
                env.pipe.send_text('/model model-after\r')
                self.wait(switched)
                env.pipe.send_text('/permissions read-only\r')
                self.wait(updated)
                env.pipe.send_text('/clear\r')
                self.wait(cleared)
                env.pipe.send_text('/provider openai\r')
                self.wait(url_prompt)
                env.pipe.send_text('\r')
                self.wait(provider_changed)
                env.pipe.send_text('/quit\r')

            env.send(keys)
            with patch('miniagent.cli.Terminal', return_value=env.ui), \
                    patch('miniagent.config.user_directory', return_value=workspace / 'profile'):
                self.assertEqual(main(['-C', directory, '--provider', 'deepseek', '--model', 'model-before',
                                       '--no-save', '--no-update-check']), 0)
            self.assertEqual(env.output.getvalue(), '')

    def test_shift_left_withdraws_only_newest_and_preserves_draft(self):
        with self.terminal() as env:
            ready, resubmit, submitted = [threading.Event() for _ in range(3)]
            def rendered(app, text):
                if app.current_buffer.text == 'B' and env.ui._pending_inputs == ['A']:
                    ready.set()
                if env.ui._pending_inputs == ['B']:
                    submitted.set()
            self.observe(env.ui, rendered)
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('A\rB\r\x1b[1;2D')
                self.wait(resubmit)
                env.pipe.send_text('\r')
            def work():
                env.ui.tool('poll_command', {'job_id': 'j'})
                self.wait(ready)
                buf = env.ui._input_buffer
                self.assertEqual(buf.cursor_position, 1)
                self.assertFalse(env.ui.withdraw_pending_input(buf))
                self.assertEqual(env.ui.take_pending_inputs(), ['A'])
                resubmit.set()
                self.wait(submitted)
                self.assertEqual(env.ui.take_pending_inputs(), ['B'])
                self.assertFalse(env.ui.withdraw_pending_input(buf))
                env.ui.result({'ok': True})
            env.send(keys)
            env.ui.run_action(work, allow_input=True)

    def test_withdraw_and_take_are_exclusive(self):
        from prompt_toolkit.buffer import Buffer
        ui = Terminal(Redactor(), plain=True)
        ui._busy = ui._accept_followups = True
        for _ in range(20):
            ui._pending_inputs = ['A', 'B']
            buf = Buffer()
            taken = []
            gate = threading.Barrier(2)
            def take():
                gate.wait()
                taken.extend(ui.take_pending_inputs())
            worker = threading.Thread(target=take)
            worker.start()
            gate.wait()
            ui.withdraw_pending_input(buf)
            worker.join()
            self.assertEqual(taken + ([buf.text] if buf.text else []), ['A', 'B'])

    def test_status_scrolls_and_closes_without_transcript(self):
        from miniagent.panels import Panel
        with self.terminal() as env:
            env.ui.color = True
            colors = set()
            visible, scrolled = threading.Event(), threading.Event()
            def rendered(app, text):
                info = app.menu_window.render_info
                if info and env.ui._request:
                    if '目录' in ''.join(t for _, t in info.ui_content.get_line(0)):
                        screen = app.renderer.last_rendered_screen
                        pos = screen.visible_windows_to_write_positions[app.menu_window]
                        for y in (pos.ypos - 2, pos.ypos - 1, pos.ypos, pos.ypos + pos.height):
                            for x in range(pos.width - 1):
                                style = screen.data_buffer[y][x].style
                                colors.add(app.style.get_attrs_for_style_str(style).bgcolor)
                        visible.set()
                    if env.ui._request.get('index', 0):
                        scrolled.set()
            self.observe(env.ui, rendered)
            def keys():
                self.wait(visible)
                env.pipe.send_text('\x1b[6~')
                self.wait(scrolled)
                env.pipe.send_text('\x1b')
            before = list(env.ui.events)
            env.send(keys)
            panel = Panel('状态', env.ui._safe)
            panel.status([('目录', '中文目录/' * 100)] * 5)
            env.ui.show_panel(panel)
            self.assertEqual(colors, {'34373d'})
            self.assertEqual(env.ui.events, before)

    def test_empty_enter_confirms_batch_during_manual_compact(self):
        from miniagent.commands import work
        with self.terminal() as env:
            ui = env.ui
            self.assertEqual(ui._pending_queue.delay, 3)
            ui._pending_queue.delay = 60
            queued, submitted = threading.Event(), threading.Event()
            def rendered(app, text):
                if len(ui._pending_inputs) == 2:
                    queued.set()
                if ui._pending_queue.waiting:
                    submitted.set()
            self.observe(ui, rendered)
            def compact(force, instructions):
                self.assertTrue(force)
                self.assertEqual(instructions, '保留测试')
                env.pipe.send_text('第一条\r第二条\r')
                self.wait(queued)
                return True
            def confirm():
                self.wait(submitted)
                env.pipe.send_text('\r')
            env.send(confirm)
            work(SimpleNamespace(ui=ui, connect=lambda: None, processes=None,
                                 agent=SimpleNamespace(compact=compact, client=None)), '/compact', '保留测试')
            self.assertEqual(ui.take_pending_inputs(), ['第一条', '第二条'])
            self.assertFalse(ui._stopping)

    def test_manual_compact_keeps_withdrawal_window(self):
        from miniagent.commands import work
        with self.terminal() as env:
            queued = threading.Event()
            self.observe(env.ui, lambda app, text: queued.set() if env.ui.has_pending_inputs() else None)
            def compact(force):
                self.assertTrue(force)
                env.pipe.send_text('撤回这条\r')
                self.wait(queued)
                return True
            def withdraw():
                self.wait(queued)
                env.pipe.send_text('\x1b[1;2D')
            env.send(withdraw)
            work(SimpleNamespace(ui=env.ui, connect=lambda: None, processes=None,
                                 agent=SimpleNamespace(compact=compact, client=None)), '/compact', '')
            self.assertEqual(env.ui._input_buffer.text, '撤回这条')
            self.assertFalse(env.ui.has_pending_inputs())

    def test_running_goal_panel_and_pause_never_enqueue_a_model_prompt(self):
        from miniagent import commands, goal_commands
        from miniagent.ui import TurnPaused
        with self.terminal() as env:
            ui = env.ui
            goal = dict(status="active", objective="Verify exports", origin=0, used=12)
            session = SimpleNamespace(viewer=False, data={"goal": goal}, messages=[])
            app = SimpleNamespace(ui=ui, session=session)
            ui.running_command = lambda text: commands.running(app, text)
            opened = threading.Event()
            def inspect(agent, text):
                info = agent.menu_window.render_info
                if info:
                    content = info.ui_content
                    rows = ["".join(part[1] for part in content.get_line(i)) for i in range(content.line_count)]
                    if any("Verify exports" in row for row in rows):
                        opened.set()
            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text("/goal status\r")
                self.wait(opened)
                self.assertIn("pause", goal_commands.choices(app))
                env.pipe.send_text("\r/goal pause\r")
            def work():
                self.wait(ui._cancel_event)
                ui.check_cancelled()
            self.observe(ui, inspect)
            env.send(keys)
            with self.assertRaises(TurnPaused):
                ui.run_action(work, allow_input=True)
            self.assertFalse(ui.has_pending_inputs())

    def test_running_panel_and_shell_do_not_cancel_or_enqueue(self):
        from miniagent import commands
        with self.terminal() as env, patch('miniagent.local_shell.foreground_terminal', return_value=True), \
                patch('miniagent.local_shell._run', return_value=0) as shell:
            ui = env.ui
            controller = SimpleNamespace(ui=ui, workspace=Path.cwd())
            ui.running_command = lambda text: commands.running(controller, text)
            panel, confirm, done = [threading.Event() for _ in range(3)]

            def inspect(app, text):
                info = app.menu_window.render_info
                if info and info.ui_content.line_count > 2:
                    panel.set()
                if info and info.ui_content.line_count == 2:
                    confirm.set()
                if 'Shell 退出码 0' in text:
                    done.set()

            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text('/help\r')
                self.wait(panel)
                env.pipe.send_text('\r/shell\r')
                self.wait(confirm)
                shell.assert_not_called()
                env.pipe.send_text('\x1b[B\r')

            self.observe(ui, inspect)
            env.send(keys)
            ui.run_action(lambda: self.wait(done), allow_input=True)
            shell.assert_called_once()
            self.assertFalse(ui.has_pending_inputs())

    def test_running_task_accepts_followups_and_preserves_unsubmitted_draft(self):
        with self.terminal() as env:
            queued = threading.Event()
            drafted = threading.Event()
            reading = threading.Event()
            def rendered(app, text):
                if env.ui._pending_inputs == ['追加要求']:
                    queued.set()
                if app.current_buffer.text == '未提交草稿':
                    drafted.set()
                if env.ui._request and env.ui._request['kind'] == 'read':
                    reading.set()
            self.observe(env.ui, rendered)
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('追加要求\r')
                self.wait(queued)
                env.pipe.send_text('未提交草稿')
                self.wait(drafted)
            env.send(keys)
            env.ui.run_action(lambda: self.wait(drafted), allow_input=True)
            self.assertEqual(env.ui.take_pending_inputs(), ['追加要求'])
            def submit_draft():
                self.wait(reading)
                env.pipe.send_text('\r')
            env.send(submit_draft)
            self.assertEqual(env.ui.read(), '未提交草稿')

    def test_footer_updates_elapsed_during_work_and_hides_it_during_approval_and_idle(self):
        with self.terminal() as env:
            model_ticked, approval, tool, idle = [threading.Event() for _ in range(4)]

            def rendered(app, text):
                screen = app.renderer.last_rendered_screen
                footer = ''.join(cell.char for _, cell in sorted(screen.data_buffer[max(screen.data_buffer)].items()))
                if '正在请求模型' in footer and ' · 0s' not in footer:
                    self.assertRegex(footer, r'正在请求模型 · [1-9]\d*s')
                    model_ticked.set()
                elif '等待审批' in footer:
                    self.assertNotRegex(footer, r'等待审批 · \d+s')
                    approval.set()
                elif '正在执行工具' in footer and approval.is_set():
                    self.assertRegex(footer, r'正在执行工具 · [1-9]\d*s')
                    tool.set()
                elif '等待输入' in footer:
                    self.assertNotRegex(footer, r'等待输入 · \d+s')
                    idle.set()

            self.observe(env.ui, rendered)

            def action():
                self.wait(model_ticked)
                env.ui.tool('replace_text', {'path': 'file.txt', 'old_text': 'a', 'new_text': 'b'})
                self.assertTrue(env.ui.approve('file', 'preview'))
                self.wait(tool)
                env.ui.result({'ok': True})

            def keys():
                self.wait(approval)
                env.pipe.send_text('y')

            env.send(keys)
            env.ui.run_action(action)
            self.wait(idle)

    def test_running_ctrl_c_clears_only_draft_then_esc_returns_to_task(self):
        with self.terminal() as env:
            env.ui.release = self.fail
            drafted, cleared, opened, continued = [threading.Event() for _ in range(4)]
            ui = env.ui
            def rendered(app, text):
                info = app.menu_window.render_info
                if ui._input_buffer.text == '草稿':
                    drafted.set()
                elif info and app.menu_window in app.renderer._last_screen.visible_windows_to_write_positions:
                    rows = [''.join(item[1] for item in info.ui_content.get_line(i)) for i in range(info.ui_content.line_count)]
                    if len(rows) == 2 and '› 1. 取消任务' in rows[0] and '2. 退出' in rows[1]:
                        opened.set()
                elif opened.is_set() and ui._input_buffer.text == '新草稿':
                    continued.set()
                elif drafted.is_set() and not ui._input_buffer.text:
                    cleared.set()
            self.observe(ui, rendered)
            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text('排队内容\r草稿')
                self.wait(drafted)
                env.pipe.send_text('\x03')
                self.wait(cleared)
                self.assertFalse(ui._cancel_event.is_set())
                self.assertFalse(opened.is_set())
                env.pipe.send_text('\x03')
                self.wait(opened)
                env.pipe.send_text('\x1b新草稿')
            env.send(keys)
            ui.run_action(lambda: self.wait(continued), allow_input=True)
            self.assertEqual(ui.take_pending_inputs(), ['排队内容'])
            self.assertEqual(ui._input_buffer.text, '新草稿')

    def test_running_menu_background_closes_ui_and_keeps_worker(self):
        with self.terminal() as env:
            opened, released = threading.Event(), threading.Event()
            ui = env.ui
            ui.release = released.set

            def rendered(app, text):
                info = app.menu_window.render_info
                if info and info.ui_content.line_count == 3:
                    rows = [''.join(item[1] for item in info.ui_content.get_line(i)) for i in range(3)]
                    if '› 1. 取消任务' in rows[0] and '2. 后台运行' in rows[1] and '3. 退出' in rows[2]:
                        opened.set()

            self.observe(ui, rendered)
            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text('\x03')
                self.wait(opened)
                env.pipe.send_text('\x1b[B\r')
            env.send(keys)
            def action():
                self.wait(released)
                self.assertFalse(ui._cancel_event.is_set())
                self.assertFalse(ui.approve('shell', 'needs approval'))
                return 'finished'
            self.assertEqual(ui.run_action(action, allow_input=True), 'finished')
            self.assertTrue(ui.detached)

    def test_cancel_task_preserves_another_turn_process(self):
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import python_commands
        python_command = python_commands(self)
        with self.terminal() as env, tempfile.TemporaryDirectory() as temp, ProcessManager(
                Path(temp), lambda *args: True, env.ui.redact) as manager:
            command = python_command('import time; time.sleep(10)')
            other = manager.run(command, background=True)['job_id']
            started = threading.Event()
            current = []
            def action():
                env.ui._cancel_event.job_ids = set()
                current.append(manager.run(command, background=True)['job_id'])
                started.set()
                self.wait(env.ui._cancel_event)
            env.send(lambda: (self.wait(started), env.pipe.send_text('\x03\r')))
            with self.assertRaises(KeyboardInterrupt):
                env.ui.run_action(action, processes=manager, allow_input=True)
            self.assertEqual(manager.display_status(current[0])['status'], 'cancelled')
            self.assertFalse(manager.display_status(other)['complete'])

    def test_running_menu_exit_stops_worker_and_requests_exit(self):
        with self.terminal() as env:
            ui = env.ui
            ui.release = self.fail
            env.send(lambda: (self.wait(ui._ui_ready), env.pipe.send_text('\x03\x1b[A\r')))
            with self.assertRaises(KeyboardInterrupt):
                ui.run_action(lambda: self.wait(ui._cancel_event), allow_input=True)
            self.assertTrue(ui.exit_requested)
            self.assertFalse(ui.detached)

    def test_running_menu_expires_when_action_finishes(self):
        with self.terminal() as env:
            opened = threading.Event()
            self.observe(env.ui, lambda app, text: opened.set() if app.menu_window.render_info else None)
            env.send(lambda: (self.wait(env.ui._ui_ready), env.pipe.send_text('\x03')))
            env.ui.run_action(lambda: self.wait(opened), allow_input=True)
            env.pipe.send_text('next\r')
            self.assertEqual(env.ui.read(), 'next')

    def test_cancel_keeps_queued_followup_for_next_interactive_turn(self):
        from miniagent.ui import TurnPaused
        with self.terminal() as env:
            queued = threading.Event()
            self.observe(env.ui, lambda app, text: queued.set()
                         if env.ui._pending_inputs == ['continue later'] else None)
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('continue later\r')
                self.wait(queued)
                env.pipe.send_text('\x1b')
            env.send(keys)
            with self.assertRaises(TurnPaused):
                env.ui.run_action(lambda: self.wait(env.ui._cancel_event), allow_input=True)
            self.assertEqual(env.ui.read(), 'continue later')
            self.assertEqual(env.ui.take_pending_inputs(), [])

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

    def test_return_to_bottom_indicator_tracks_output_and_accepts_mouse_click(self):
        with self.terminal() as env:
            ui = env.ui
            ui.notice('\n'.join(f'row {i:03d}' for i in range(100)))
            at_bottom, parked, unseen, returned = (threading.Event() for _ in range(4))
            target = []

            def rendered(app, text):
                screen = app.renderer._last_screen
                for y, row in screen.data_buffer.items():
                    line = ''.join(row[x].char for x in range(app.output.get_size().columns))
                    if '无新消息' in line:
                        parked.set()
                    if '有新消息' in line:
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

    def test_ctrl_t_during_execution_expands_previous_arguments_and_result(self):
        with self.terminal() as env:
            ui = env.ui
            argument = "参数argument" * 240
            prior_output = "first-result-marker\nsecond\nthird\nfourth\nfifth"
            ui.tool("run_command", {"command": argument})
            ui.result({"ok": True, "exit_code": 0, "output": prior_output})
            summary, expanded, release = threading.Event(), threading.Event(), threading.Event()
            env.releases.append(release)
            frames = []

            def rendered(app, text):
                frames.append(text)
                if not ui.detailed and "List current" in text:
                    summary.set()
                if ui.detailed and argument in text and "first-result-marker" in text:
                    expanded.set()
            self.observe(ui, rendered)

            def action():
                ui.tool("list_directory", {"path": "current"})
                self.wait(release)
                ui.result({"ok": True, "entries": []})
                return "finished"

            def keys():
                self.wait(summary)
                env.pipe.send_text("\x14")
                self.wait(expanded)
                release.set()
            env.send(keys)
            self.assertEqual(ui.run_action(action), "finished")
            self.assertTrue(ui.detailed)
            self.assertTrue(any("first-result-marker" not in frame and "List current" in frame for frame in frames))
            self.assertIn(argument, "\n".join(frames))

    def test_foreground_command_rolls_output_before_returning(self):
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import STARTUP_TIMEOUT, python_commands
        python_command = python_commands(self)

        with self.terminal(timeout=STARTUP_TIMEOUT + 6) as env, tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            frames = []
            def rendered(app, text):
                if 'phase-one' in text and not frames:
                    frames.append(text)
                    (root / 'next').touch()
                elif 'phase-four' in text and len(frames) == 1:
                    frames.append(text)
                    (root / 'finish').touch()

            self.observe(env.ui, rendered)
            command = python_command(
                "import time, pathlib\nprint('phase-one', flush=True)\n"
                "while not pathlib.Path('next').exists(): time.sleep(.01)\n"
                "print('phase-two\\nphase-three\\nphase-four', flush=True)\n"
                "while not pathlib.Path('finish').exists(): time.sleep(.01)")
            with ProcessManager(root, lambda *a: True, env.ui.redact) as manager:
                def run():
                    env.ui.tool('run_command', {'command': 'progress probe'})
                    result = manager.run(command, timeout=STARTUP_TIMEOUT)
                    env.ui.result(result)
                    return result
                result = env.ui.run_action(run, processes=manager)
            self.assertTrue(result['ok'], result)
            self.assertNotIn('phase-one', frames[1])
            self.assertIn('phase-two', frames[1])
            self.assertIn('phase-one', result['output'])

    def test_escape_keeps_foreground_command_and_continue_observes_it_once(self):
        import json
        from miniagent.core import Agent
        from miniagent.processes import ProcessManager
        from miniagent.sessions import Session, validate_and_repair
        from miniagent.tools import ToolRegistry
        from miniagent.ui import TurnPaused
        from tests.test_core import ScriptedClient, call, completion
        from tests.process_fixtures import STARTUP_TIMEOUT, python_commands
        python_command = python_commands(self)

        with self.terminal(timeout=STARTUP_TIMEOUT + 10) as env, tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ui = env.ui
            ready = threading.Event()
            track = ui._track_job
            def started(job_id):
                track(job_id)
                ready.set()
            ui._track_job = started
            def keys():
                self.wait(ready)
                env.pipe.send_text("\x1b")
            command = python_command("from pathlib import Path;import time;open('once','a').write('x')"
                                     "\nwhile not Path('finish').exists(): time.sleep(.01)\nprint('observed')")
            launch = call('launch', json.dumps({'command': command, 'timeout': max(10, STARTUP_TIMEOUT)}), 'run_command')
            client = ScriptedClient([completion(None, [launch]), completion('verified')])
            session = Session(root, 'custom', 'fake', save=False)
            with ProcessManager(root, lambda *args: True, ui.redact) as manager:
                tools = ToolRegistry(root, manager, ui.approve, ui.redact)
                agent = Agent(client, session, tools, [], ui)
                env.send(keys)
                with self.assertRaises(TurnPaused):
                    ui.run_action(lambda: agent.run('verify', interactive=True), processes=manager)
                job, = manager.list_jobs()
                self.assertEqual(job['status'], 'running')
                self.assertEqual(session.data['active_turn']['jobs'], [job['job_id']])
                # A second Escape while automatically waiting must leave the same job attached.
                waiting = threading.Event()
                wait_until = manager._wait_until
                def wait_again(*args):
                    waiting.set()
                    return wait_until(*args)
                with patch.object(manager, '_wait_until', wait_again):
                    env.send(lambda: (self.wait(waiting), env.pipe.send_text("\x1b")))
                    with self.assertRaises(TurnPaused):
                        ui.run_action(lambda: agent.run(interactive=True), processes=manager)
                self.assertEqual([row['job_id'] for row in manager.list_jobs()], [job['job_id']])
                self.assertEqual(manager.display_status(job['job_id'])['status'], 'running')
                (root / 'finish').touch()
                self.assertTrue(manager.wait_for_job(job['job_id'], STARTUP_TIMEOUT * 1000))
                self.assertTrue(manager.list_jobs()[0]['complete'])
                self.assertTrue(manager.completion_blockers())
                self.assertTrue(ui.run_action(lambda: agent.run(interactive=True), processes=manager))
                self.assertFalse(manager.completion_blockers())
                self.assertEqual((root / 'once').read_text(encoding='utf-8'), 'x')
                self.assertIn('observed', client.requests[-1]['messages'][-1]['content'])
                self.assertEqual([m['content'] for m in session.messages if m['role'] == 'user'], ['verify'])
                self.assertEqual(validate_and_repair(session.messages), session.messages)

    def test_ctrl_c_cancels_worker_and_returns_to_next_input(self):
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import python_commands
        python_command = python_commands(self)
        with self.terminal() as env, tempfile.TemporaryDirectory() as temp, ProcessManager(
                Path(temp), lambda *args: True, env.ui.redact) as manager:
            job = manager.run(python_command('import time; time.sleep(10)'), background=True)
            ready, cancelled = threading.Event(), threading.Event()
            self.observe(env.ui, lambda app, text: ready.set() if "Run waiting" in text else None)

            def action():
                env.ui.tool("run_command", {"command": "waiting"})
                self.wait(env.ui._cancel_event)
                try:
                    env.ui.check_cancelled()
                except KeyboardInterrupt:
                    cancelled.set()
                    raise

            def keys():
                self.wait(ready)
                env.pipe.send_text("\x03\r")
            env.send(keys)
            with self.assertRaises(KeyboardInterrupt):
                env.ui.run_action(action, processes=manager)
            self.assertEqual(manager.display_status(job['job_id'])['status'], 'cancelled')
            self.assertTrue(cancelled.is_set())
            app = env.ui._app
            self.assertTrue(app.is_running)
            self.assertIsNone(env.ui.current_tool)
            env.pipe.send_text("继续 next\r")
            self.assertEqual(env.ui.read(), "继续 next")
            self.assertIs(env.ui._app, app)

    def test_approval_accept_and_decline_survive_live_detail_toggle(self):
        for answer, expected in [("y", True), ("n", False)]:
            with self.subTest(answer=answer), self.terminal() as env:
                ready, expanded = threading.Event(), threading.Event()
                diff = "--- a/中文.py\n+++ b/中文.py\n@@ -1 +1 @@\n-old\n+new\n"
                frames = []

                def rendered(app, text):
                    frames.append(text)
                    if env.ui._approval is not None and "允许执行" in text:
                        (expanded if env.ui.detailed else ready).set()
                self.observe(env.ui, rendered)

                def action():
                    env.ui.tool("replace_text", {"path": "中文.py", "old_text": "old", "new_text": "new"})
                    allowed = env.ui.approve("file", diff)
                    env.ui.result({"ok": allowed, "error": "declined"} if not allowed else {"ok": True})
                    return allowed

                def keys():
                    self.wait(ready)
                    env.pipe.send_text("\x14")
                    self.wait(expanded)
                    env.pipe.send_text(answer)
                env.send(keys)
                self.assertEqual(env.ui.run_action(action), expected)
                self.assertIsNone(env.ui._approval)
                self.assertTrue(any("+new" in frame and "允许执行" in frame for frame in frames))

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

    def test_ctrl_c_releases_pending_approval_without_performing_operation(self):
        with self.terminal() as env:
            ready = threading.Event()
            performed = []
            self.observe(env.ui, lambda app, text: ready.set() if "允许执行" in text else None)

            def action():
                env.ui.tool("create_file", {"path": "new.py", "content": "new"})
                if env.ui.approve("file", "+new"):
                    performed.append("write")

            def keys():
                self.wait(ready)
                env.pipe.send_text("\x03y\r")
            env.send(keys)
            with self.assertRaises(KeyboardInterrupt):
                env.ui.run_action(action)
            self.assertEqual(performed, [])
            self.assertIsNone(env.ui._approval)
            self.assertTrue(env.ui._app.is_running)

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

    def test_session_picker_types_filters_and_returns_from_details(self):
        from unittest.mock import Mock
        from miniagent.session_manager import SessionManager
        from miniagent.session_picker import SessionPicker

        with self.terminal() as env:
            session = Mock(data={"id": "current"}, viewer=False)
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

    def test_execution_hides_cursor_and_reuses_app_without_reprinting_transcript(self):
        with self.terminal() as env:
            ready, release = threading.Event(), threading.Event()
            env.releases.append(release)
            apps = []

            def rendered(app, text):
                apps.append(app)
                if env.ui._busy and 'Run active' in text:
                    self.assertIs(app.layout.current_window, app.composer_window)
                    self.assertFalse(app.renderer._last_screen.show_cursor)
                    ready.set()
            self.observe(env.ui, rendered)

            def action():
                env.ui.tool('run_command', {'command': 'active'})
                self.wait(release)
                env.ui.result({'ok': True, 'exit_code': 0})

            def keys():
                self.wait(ready)
                env.pipe.send_text('\x1b[5~')
                release.set()
            env.send(keys)
            env.ui.run_action(action)
            app = env.ui._app
            env.ui.run_action(lambda: env.ui.notice('completed'))
            self.assertIs(env.ui._app, app)
            self.assertTrue(app.is_running)
            self.assertEqual(env.output.getvalue(), '')
            self.assertTrue(all(item is app for item in apps))
            env.ui.close()
            self.assertFalse(app.is_running)
            self.assertIsNone(env.ui._ui_thread)

    def test_failed_tool_and_model_usage_appear_once_live_and_not_after_exit(self):
        with self.terminal() as env:
            rendered = threading.Event()
            failure = 'Search needle in . · 失败'
            usage = '本次请求用量 · 输入 100（缓存 未知） · 输出 20（推理 未知）'

            def inspect(app, text):
                if usage in text:
                    self.assertEqual(text.count(failure), 1)
                    self.assertEqual(text.count(usage), 1)
                    self.assertLess(text.index(failure), text.index(usage))
                    rendered.set()

            def action():
                env.ui.tool('search_text', {'query': 'needle'})
                env.ui.result(tool_failure('PATH_DENIED', 'Protected path'))
                env.ui.usage({'prompt_tokens': 100, 'completion_tokens': 20})
                self.assertEqual(''.join(t for _, t in env.ui.fragments()).count(usage), 1)
                env.ui.toggle_details()
                self.wait(rendered)

            self.observe(env.ui, inspect)
            env.ui.run_action(action)
            self.assertEqual(env.output.getvalue(), '')
            env.ui.close()
            env.ui.close()
            self.assertEqual(env.output.getvalue(), '')

    def test_exit_does_not_replay_restored_or_new_messages_to_attachment(self):
        with self.terminal() as env:
            writes = []
            env.ui.attachment = SimpleNamespace(write=writes.append)
            env.ui.restore([{'role': 'user', 'content': 'private history'}])
            env.ui.user('new message')
            env.ui.close()
            self.assertEqual(writes, [])
            self.assertEqual(env.output.getvalue(), '')

    def test_enhanced_cli_preserves_command_results_and_fatal_errors_without_history(self):
        from miniagent.cli import main

        def start(app):
            app.ui.restore([{'role': 'assistant', 'content': 'private history'}])
            if app.args.prompt:
                app.ui.print('task result')
            elif app.args.list_sessions:
                app.ui.print('session list')
            else:
                raise ValueError('startup failed')
            return 0

        for args, code, expected in ((['-p', 'query'], 0, 'task result'),
                                     (['--list-sessions'], 0, 'session list'), ([], 1, 'startup failed')):
            with self.subTest(args=args), self.terminal() as env, \
                    patch('miniagent.cli.Terminal', return_value=env.ui), \
                    patch('miniagent.cli.Application.start', start):
                self.assertEqual(main(args), code)
                self.assertIn(expected, env.output.getvalue())
                self.assertNotIn('private history', env.output.getvalue())

    def test_idle_resize_reflows_records_and_keeps_input_focused(self):
        from prompt_toolkit.data_structures import Size
        with self.terminal() as env:
            size = [Size(rows=32, columns=90)]
            env.ui.editor.app.output.get_size = lambda: size[0]
            env.ui.notice('中文API' * 150)
            initial, resized = threading.Event(), threading.Event()
            draft = '未提交 draft'
            frames = []

            def rendered(app, text):
                buffer = env.ui.editor.default_buffer
                if buffer.text != draft:
                    return
                width = app.transcript_window.render_info.window_width
                self.assertIs(app.layout.current_window, app.composer_window)
                self.assertEqual(buffer.cursor_position, len(draft))
                frames.append(width)
                (resized if width == 50 else initial).set()
            self.observe(env.ui, rendered)

            def keys():
                env.pipe.send_text(draft)
                self.wait(initial)
                size[0] = Size(rows=24, columns=50)
                # No keystroke or explicit invalidate: the renderer must notice
                # a resize while its input is otherwise idle.
                self.wait(resized)
                env.pipe.send_text('\r')
            env.send(keys)
            self.assertEqual(env.ui.read(), draft)
            self.assertIn(90, frames)
            self.assertIn(50, frames)

    def test_secret_input_is_masked_and_never_saved_to_history_or_transcript(self):
        with self.terminal() as env:
            secret = 'test-private-key-123'
            shown = threading.Event()
            frames = []

            def rendered(app, text):
                screen = app.renderer._last_screen
                if screen is None:
                    return
                frame = '\n'.join(''.join(cell.char for _, cell in sorted(row.items()))
                                  for _, row in sorted(screen.data_buffer.items()))
                frames.append(frame)
                if env.ui.editor.default_buffer.text == secret and '*' * len(secret) in frame:
                    shown.set()
            self.observe(env.ui, rendered)

            def keys():
                env.pipe.send_text(secret)
                self.wait(shown)
                env.pipe.send_text('\r')
            env.send(keys)
            self.assertEqual(env.ui.ask('API key', secret=True), secret)
            self.assertTrue(shown.is_set())
            self.assertTrue(any('API key › ' in frame and '*' * len(secret) in frame
                                for frame in frames))
            self.assertNotIn(secret, '\n'.join(frames))
            self.assertEqual(list(env.ui.editor.history.get_strings()), [])
            self.assertEqual(env.ui.events, [])
            self.assertEqual(env.ui.editor.default_buffer.text, '')

    def test_configuration_accepts_line_feed_and_bracketed_key_paste(self):
        with self.terminal() as env:
            secret = 'test-pasted-key-456'
            ready, pasted = threading.Event(), threading.Event()
            address_ready = threading.Event()

            def rendered(app, text):
                request = env.ui._request
                if request and request.get('secret'):
                    ready.set()
                    if env.ui.editor.default_buffer.text.strip() == secret:
                        pasted.set()
                elif request and request.get('label') == 'GPT API 地址':
                    address_ready.set()
            self.observe(env.ui, rendered)

            def keys():
                self.wait(ready)
                env.pipe.send_text('\x1b[200~' + secret + '\r\n\x1b[201~')
                self.wait(pasted)
                env.pipe.send_text('\n')
                self.wait(address_ready)
                env.pipe.send_text('https://example.com/v1\n')
            env.send(keys)
            self.assertEqual(env.ui.ask('API key', secret=True), secret)
            self.assertEqual(list(env.ui.editor.history.get_strings()), [])
            self.assertEqual(env.ui.events, [])
            self.assertEqual(env.ui.ask('GPT API 地址'), 'https://example.com/v1')

    def test_first_time_credentials_can_be_entered_saved_and_reloaded(self):
        from miniagent.config import Config, key_path, load_api_key
        from miniagent.settings import credentials

        with tempfile.TemporaryDirectory() as directory, self.terminal() as env:
            root = Path(directory)
            config = Config(provider='openai', base_url='https://example.com/v1')
            secret = 'test-first-machine-key'
            input_ready, save_ready = threading.Event(), threading.Event()

            def rendered(app, text):
                request = env.ui._request
                if request and request['kind'] == 'ask' and request.get('secret'):
                    input_ready.set()
                elif request and request['kind'] == 'choose':
                    save_ready.set()
            self.observe(env.ui, rendered)

            def keys():
                self.wait(input_ready)
                env.pipe.send_text(secret + '\r')
                self.wait(save_ready)
                env.pipe.send_text('\x1b[B\r' if persist else '\r')

            with patch('miniagent.config.user_directory', return_value=root / 'profile'):
                for persist in (False, True):
                    input_ready.clear()
                    save_ready.clear()
                    self.assertFalse(key_path(config).exists())
                    env.send(keys)
                    self.assertEqual(credentials(env.ui, config, root, env.ui.redact), secret)
                    self.assertEqual(key_path(config).exists(), persist)
                self.assertEqual(load_api_key(config, root), secret)
                self.assertEqual(key_path(config).read_text(encoding='utf-8'), secret + '\n')
            self.assertEqual(list(env.ui.editor.history.get_strings()), [])
            self.assertEqual(env.ui.events, [])
            self.assertEqual(env.ui.editor.default_buffer.text, '')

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


if __name__ == "__main__":
    unittest.main()
