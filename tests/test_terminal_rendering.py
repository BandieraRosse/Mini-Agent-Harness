"""Exercise keyboard input against the actual prompt_toolkit applications."""
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from miniagent.security import Redactor
from miniagent.tool_errors import tool_failure
from miniagent.ui import Terminal
from tests.terminal_case import LiveTerminalCase


class TranscriptRenderingTests(LiveTerminalCase):
    def test_status_frames_reuse_lines_but_scroll_and_append_stay_live(self):
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.formatted_text import split_lines
        with self.terminal() as env:
            ui = env.ui
            ui.print('line\n' * 300)
            app = ui._make_app()
            control = app.transcript_window.content
            with set_app(app), patch('miniagent.terminal_layout.split_lines', wraps=split_lines) as split:
                control.preferred_height(80, 20, True, None)
                first = control.create_content(80, 20)
                self.assertGreater(first.cursor_position.y, 290)
                ui._scroll_line = 2
                for _ in range(3):
                    app.render_counter += 1
                    self.assertEqual(control.create_content(80, 20).cursor_position.y, 2)
                self.assertEqual(split.call_count, 1)
                ui.print('new line')
                app.render_counter += 1
                updated = control.create_content(80, 20)
                self.assertGreater(updated.line_count, first.line_count)
                self.assertEqual(split.call_count, 2)
                self.assertIs(updated.get_line(0), first.get_line(0))
                tail = ''.join(text for _, text in split.call_args.args[0])
                self.assertIn('new line', tail)
                self.assertNotIn('line\n' * 300, tail)

    def test_reuse_stops_at_changed_style_or_partial_row_and_preserves_old_frame(self):
        from prompt_toolkit.formatted_text import split_lines
        from miniagent.terminal_layout import _reuse_transcript_lines
        prefix = [('a', '中\n\n'), ('b', 'partial')]
        old = prefix + [('c', ' tail\n'), ('d', 'end')]
        lines = list(split_lines(old))
        for new in [prefix[:1], prefix, prefix + [('c', ' changed\n')],
                    old + [('', ' more')], [('x', '中\n\n'), *old[1:]], []]:
            with self.subTest(new=new):
                result = _reuse_transcript_lines(old, lines, new)
                self.assertEqual(result, list(split_lines(new)))
                self.assertEqual(lines, list(split_lines(old)))

    def test_stream_rollback_and_history_restore_replace_visible_lines(self):
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.formatted_text import split_lines
        with self.terminal() as env:
            ui = env.ui
            ui.print('stable\n' * 30)
            app = ui._make_app()
            control = app.transcript_window.content

            def frame():
                app.render_counter += 1
                content = control.create_content(80, 20)
                lines = [content.get_line(i) for i in range(content.line_count)]
                self.assertEqual(lines, list(split_lines(control.source)))
                return ''.join(text for _, text in control.source)

            with set_app(app):
                ui.begin_request()
                ui.stream('provisional output ' * 20)
                self.assertIn('provisional', frame())
                ui.reconcile_preview(None)
                self.assertNotIn('provisional', frame())
                ui.end_request()
                ui.restore([{'role': 'user', 'content': 'replacement'}])
                restored = frame()
                self.assertIn('replacement', restored)
                self.assertNotIn('stable', restored)

    def test_tabs_measure_only_the_prefix_of_the_tabbed_line(self):
        from miniagent.terminal_layout import _expand_transcript_tabs, get_cwidth
        with patch('miniagent.terminal_layout.get_cwidth', wraps=get_cwidth) as width:
            history = 'no tabs here\n' * 1000
            expanded, tabs = _expand_transcript_tabs([('', history + '中'), ('', 'a\tend')])
            self.assertEqual(width.call_count, 2)
            self.assertEqual(expanded[-1], ('', 'a end'))
            self.assertEqual(tabs, [(len(history) + 2, len(history) + 3)])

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
