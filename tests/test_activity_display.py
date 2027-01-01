import asyncio
import importlib.util
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from miniagent.activity import Activity, activity_label, bind_activity, footer_state
from miniagent.change_tracker import ChangeTracker
from miniagent.commands import info_panel
from miniagent.panels import Panel
from miniagent.security import Redactor
from miniagent.tables import get_cwidth
from miniagent.ui import Terminal


class ActivityDisplayTests(unittest.TestCase):
    def setUp(self):
        self.ui = Terminal(Redactor(), plain=True)
        self.ui.editor = object()

    def text(self):
        return ''.join(text for _, text in self.ui.fragments())

    def test_stream_stages_attempt_counters_and_cleanup(self):
        self.ui._busy = True
        self.ui.begin_request()
        progress = self.ui.activity
        progress.attempt()
        progress.receive(2048)
        progress.delta('reasoning_content', '中')
        self.assertIn('正在思考', activity_label(self.ui))
        progress.delta('response.custom_tool_call_input.delta', 'abc')
        progress.delta('response.output_text.done', 'abc')
        self.assertIn('正在生成工具调用', activity_label(self.ui))
        self.assertIn('2.0 KiB', progress.label())
        self.assertIn('≈2 tokens', progress.label())
        self.ui.end_request()
        self.assertEqual(activity_label(self.ui), '')
        self.assertEqual(progress.units, 0)
        self.assertIsInstance(progress, Activity)

    def test_reconnect_activity_and_footer_state_lifecycle(self):
        self.ui._busy = True
        progress = self.ui.activity
        progress.reconnect(2, 4.0, '连接超时')
        self.assertTrue(progress.reconnecting)
        self.assertEqual(footer_state(self.ui), '等待网络恢复（持续重连中）')
        self.assertIn('网络波动，持续重连（连接超时 · 第 2 次）', activity_label(self.ui))
        self.assertIn('恢复后自动继续', activity_label(self.ui))
        progress.attempt(128, reconnect_attempt=2)
        self.assertTrue(progress.reconnecting)
        self.assertIn('正在重连（第 2 次尝试）', activity_label(self.ui))
        progress.receive(64)
        self.assertFalse(progress.reconnecting)
        self.assertEqual(footer_state(self.ui), '执行中')
        progress.waiting_tail()
        self.assertIn('正在等待响应收尾', activity_label(self.ui))

    def test_group_preserves_details_wall_time_round_and_restore(self):
        calls = []
        results = []
        self.ui.begin_request()
        self.ui.current_round = 4
        for i in range(2):
            name = f'f{i}.txt'
            args = dict(path=name)
            calls.append(dict(id=name, function=dict(name='read_file', arguments=json.dumps(args))))
            result = dict(ok=True, content=name)
            message = dict(role='tool', tool_call_id=name, content=json.dumps(result),
                           tool_ms=500, started_ms=i*100, parallel=True)
            results.append(message)
            self.ui.tool('read_file', args, call_id=name)
            self.ui.result(result, elapsed=.5, timing=message)
        counts = dict(round=4, prompt=51, completion=12, reasoning=4, cached=8)
        for restore in (False, True):
            if restore:
                self.ui.restore([dict(role='assistant', tool_calls=calls), *results], {'message_usage': {'0': counts}})
            text = self.text()
            self.assertIn('第 4 轮 · 读取 2 次 · 0.60s', text)
            self.assertNotIn('f1.txt', text)
            first = self.ui.events[0]
            self.ui.toggle_record(first.fold)
            self.assertIn('f1.txt', self.text())
            self.ui.toggle_record(first)
            self.assertIn('ID: f0.txt · 并行', self.text())
            self.assertEqual(first.elapsed, .5)
            self.assertIsNotNone(first.result_tokens)
            if restore:
                self.assertIn('输入 51', self.text())

    def test_failure_and_new_round_are_not_grouped(self):
        for group, ok in [(1, True), (1, False), (1, True), (2, True)]:
            self.ui._group = group
            self.ui.tool('list_directory', {})
            self.ui.result(dict(ok=ok))
        self.assertNotIn('已探索', self.text())

    def test_only_confirmed_edits_and_external_changes(self):
        tracker = ChangeTracker()
        disk = {}
        def edit(path, after):
            tracker.begin('replace_text')
            tracker.prepare(path, disk.get(path), after)
            disk[path] = after
            tracker.applied(path)
            tracker.finish({'ok': True})
        disk['old'] = b'user work\n'
        edit('old', b'user work\nnew\n')
        edit('old', b'user work\n')
        edit('new', b'draft\n')
        edit('new', b'final\ntext\n')
        edit('mixed', b'one\n')
        disk['mixed'] += b'outside\n'
        edit('mixed', b'two\n')
        edit('changed', b'first')
        disk['changed'] = b'external'
        summary = tracker.summary(disk.__getitem__)
        self.assertEqual(summary.rows, [('new', (2, 0)), ('mixed', None), ('changed', None)])
        self.ui.report_changes(summary)
        self.assertIn('+2 -0', self.text())
        self.ui.toggle_record(summary)
        self.assertIn('mixed', self.text())

    def test_usage_summary_and_ranked_tools(self):
        app = SimpleNamespace(ui=self.ui, agent=Mock())
        self.ui.local_usage = dict(prompt=1250, completion=15, cached_missing=True, partial_history=True,
                                   compression=dict(prompt=20), sent_bytes=1024)
        summary = info_panel(app, '/usage', '').text()
        self.assertIn('恢复后累计: 1,265 tokens', summary)
        self.assertIn('输入: 1,250（含缓存 0+未知）', summary)
        self.assertIn('压缩请求: 输入 20', summary)
        self.assertIn('流量: 1.0 KiB', summary)
        app.agent.tool_statistics.return_value = {
            'call_a': dict(name='custom', arguments=2, result=5, outcome='unknown'),
            'call_b': dict(name='read_file', arguments=1, result=2000, outcome='failed')}
        panel = info_panel(app, '/usage', '', tab=1)
        text = panel.text()
        self.assertLess(text.index('读取文件  2,001  1  1'), text.index('custom  7  1  0（另有 1 次未知）'))
        self.assertNotIn('call_b', text)
        for width in (24, 48, 80):
            rendered = ''.join(t for _, t in panel.fragments({'index': 0}, width))
            self.assertTrue(all(get_cwidth(line) <= width for line in rendered.splitlines()))

    def test_width_and_panel_isolation(self):
        app = SimpleNamespace(ui=self.ui, processes=Mock(), skills=Mock(), session=Mock())
        app.session.recent_logs.return_value = ['diagnostic']
        app.processes.list_jobs.return_value = []
        app.skills.errors = app.skills.entries = app.skills.list.return_value = []
        app.session.data = {}
        for cmd, arg in (('/jobs', ''), ('/help', ''), ('/logs', ''), ('/skills', '')):
            panel = info_panel(app, cmd, arg)
            self.assertTrue(panel.text())
        self.assertFalse(self.ui.events)
        panel = info_panel(app, '/usage', '', tab=2)
        self.assertIn('暂无逐轮用量', panel.text())
        self.assertFalse(self.ui.events)
        panel = Panel("test", str)
        panel.status([('目录', '中文路径/' * 90)])
        for width in (40, 60, 80, 120, 160):
            rendered = ''.join(t for _, t in panel.fragments({'index': 0}, width))
            self.assertTrue(all(get_cwidth(line) <= width for line in rendered.splitlines()))

    def test_confirm_freezes_only_existing_entries(self):
        queue = self.ui._pending_queue
        queue.enqueue('first')
        self.assertTrue(queue.confirm())
        self.assertFalse(queue.editable())
        queue.enqueue('second')
        self.assertGreater(queue.remaining(), 0)
        buffer = Mock()
        self.assertTrue(queue.withdraw(buffer))
        buffer.insert_text.assert_called_once_with('second')
        self.assertFalse(queue.withdraw(buffer))
        self.assertEqual(self.ui.take_ready_pending_inputs(), ['first'])
        self.assertEqual(self.ui.take_pending_inputs(), [])

    def test_activity_notifies_on_stage_transitions_and_first_bytes(self):
        hits = []
        bind_activity(self.ui, lambda: hits.append(self.ui.activity.phase))
        progress = self.ui.activity
        progress.attempt(512)
        self.assertEqual(len(hits), 1)
        self.assertEqual(progress.sent, 512)
        progress.receive(128)
        progress.receive(256)
        self.assertEqual(len(hits), 2)
        progress.delta('reasoning_content', '思')
        progress.delta('reasoning_content', '考')
        self.assertEqual(len(hits), 3)
        progress.delta('content', '答复')
        progress.delta('content', '继续')
        self.assertEqual(len(hits), 4)
        progress.retry(1, 3, 2.0, 503)
        self.assertEqual(len(hits), 5)

    @unittest.skipUnless(importlib.util.find_spec('prompt_toolkit'), 'prompt-toolkit is not installed')
    def test_mid_render_transitions_and_live_card_never_trigger_window_too_small(self):
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.input.defaults import create_pipe_input
        from prompt_toolkit.layout.mouse_handlers import MouseHandlers
        from prompt_toolkit.layout.screen import Screen, WritePosition
        from prompt_toolkit.output import DummyOutput
        from miniagent.terminal_app import build_app
        from miniagent.ui import STYLES

        class SizedOutput(DummyOutput):
            def get_size(self):
                return Size(rows=25, columns=100)

        def render_text(app, *, use_hooks):
            wp = WritePosition(0, 0, 100, 25)
            screen = Screen()
            app.render_counter += 1
            if use_hooks:
                app.before_render.fire()
            try:
                app.layout.container.write_to_screen(screen, MouseHandlers(), wp, '', True, None)
            finally:
                if use_hooks:
                    app.after_render.fire()
            return '\n'.join(
                ''.join(screen.data_buffer[y][x].char for x in range(100)).rstrip()
                for y in range(25)
            )

        async def exercise():
            terminal = Terminal(Redactor(), plain=True)
            with create_pipe_input() as pipe:
                terminal.editor = SimpleNamespace(
                    history=InMemoryHistory(),
                    app=SimpleNamespace(input=pipe, output=SizedOutput()),
                )
                terminal.set_header('w', 'openai', 'gpt', save=True)
                for index in range(30):
                    terminal.print(f'line {index}')
                app = build_app(terminal, STYLES)
                orig_write = app.transcript_window.write_to_screen

                def flip_activity(*args, **kwargs):
                    res = orig_write(*args, **kwargs)
                    terminal._busy = True
                    terminal.begin_request()
                    terminal.activity.attempt(2048)
                    return res

                app.transcript_window.write_to_screen = flip_activity
                with set_app(app):
                    # Even without before_render hooks, flat layout avoids nested HSplit overflow.
                    text = render_text(app, use_hooks=False)
                    self.assertNotIn('Window too small', text)
                    self.assertIn('›', text)

                    # Reset and verify FrameState freezes mid-frame menu/card/activity flips.
                    terminal._busy = False
                    terminal.activity.reset()
                    card = SimpleNamespace(
                        fragments=lambda cols, rows: [('class:heading', 'DOWNLOAD CARD')],
                        footer=lambda: ' CARD FOOTER',
                    )

                    def flip_all(*args, **kwargs):
                        res = orig_write(*args, **kwargs)
                        terminal._busy = True
                        terminal.begin_request()
                        terminal.activity.attempt(4096)
                        terminal._request = {'kind': 'choose', 'label': 'Menu', 'options': [('a', 'A')],
                                             'headings': {}, 'index': 0, 'lines': [0]}
                        terminal.live_card = card
                        return res

                    app.transcript_window.write_to_screen = flip_all
                    first = render_text(app, use_hooks=True)
                    self.assertNotIn('Window too small', first)
                    self.assertNotIn('DOWNLOAD CARD', first)
                    self.assertIn('›', first)

                    app.transcript_window.write_to_screen = orig_write
                    terminal._request = None
                    with_card = render_text(app, use_hooks=True)
                    self.assertNotIn('Window too small', with_card)
                    self.assertIn('DOWNLOAD CARD', with_card)
                    self.assertIn('CARD FOOTER', with_card)
                    self.assertNotIn('正在等待模型响应', with_card)
                    self.assertNotIn('›', with_card)

                    terminal.live_card = None
                    with_progress = render_text(app, use_hooks=True)
                    self.assertNotIn('Window too small', with_progress)
                    self.assertIn('正在等待模型响应', with_progress)
                    self.assertIn('4.0 KiB', with_progress)
                    self.assertIn('›', with_progress)

        asyncio.run(exercise())
