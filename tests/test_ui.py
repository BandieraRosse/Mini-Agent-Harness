import json
import contextlib
import io
import importlib.util
import unittest
from unittest.mock import patch

from miniagent.security import Redactor, StreamRedactor
from miniagent.ui import Terminal, terminal_text


def send_after_prompt(terminal, pipe, *keys):
    """Send exactly one input per rendered request, including configuration prompts."""
    build = terminal._make_app
    inputs = iter(keys)
    previous = None

    def rendered(app):
        nonlocal previous
        request = terminal._request
        if request is not None and request is not previous:
            previous = request
            pipe.send_text(next(inputs))

    def make_app():
        app = build()
        app.after_render += rendered
        return app

    terminal._make_app = make_app


class UITests(unittest.TestCase):
    def test_reasoning_usage_note_depends_on_current_public_summary(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        for summary, tokens in [('public', 5), (None, 5), (None, 0), (None, None)]:
            ui.begin_request()
            ui.finish_summary(summary)
            ui.end_request()
            ui.usage({'output_tokens_details': {'reasoning_tokens': tokens}})
            self.assertEqual('未收到公开摘要' in ui.events[-1].text, bool(tokens and not summary))
        self.assertIn('推理 未知', ui.events[-1].text)

    def test_restore_shows_unconfirmed_reply_without_repeating_identical_confirmation(self):
        terminal = Terminal(Redactor(), plain=True)
        terminal.restore([{'role': 'assistant', 'content': 'earlier reply', 'phase_missing': True},
                          {'role': 'assistant', 'content': 'earlier reply', 'phase': 'final_answer',
                           'phase_confirmation': True},
                          {'role': 'assistant', 'content': 'deferred final', 'phase': 'final_answer',
                           'completion_deferred': True},
                          {'role': 'assistant', 'content': 'accepted', 'phase': 'final_answer'}])
        shown = ''.join(text for _, text in terminal.fragments())
        self.assertEqual(shown.count('earlier reply'), 1)
        self.assertIn('回复阶段未确认', shown)
        self.assertIn('上一条回复的阶段已确认', shown)
        self.assertNotIn('deferred final', shown)
        self.assertIn('accepted', shown)

    @unittest.skipUnless(importlib.util.find_spec('prompt_toolkit'), 'prompt-toolkit is not installed')
    def test_enhanced_job_timer_refreshes_without_model_poll(self):
        import threading
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from miniagent.terminal_app import ensure_app

        with create_pipe_input() as pipe:
            def factory(**kwargs):
                return PromptSession(input=pipe, output=DummyOutput(), **kwargs)
            with patch('sys.stdin.isatty', return_value=True), patch(
                    'prompt_toolkit.PromptSession', side_effect=factory):
                terminal = Terminal(Redactor())
            finished = threading.Event()
            calls = []
            terminal.tool('run_command', {'command': 'timer probe'})
            record = terminal.current_tool

            def snapshot():
                calls.append(len(calls) + 1)
                complete = len(calls) >= 2
                if complete:
                    finished.set()
                return {'ok': True, 'status': 'completed' if complete else 'running',
                        'complete': complete, 'elapsed': len(calls), 'timeout': 10,
                        'remaining': 0 if complete else 9, 'exit_code': 0 if complete else None}

            record.status_provider = snapshot
            try:
                ensure_app(terminal, {})
                self.assertTrue(finished.wait(3))
            finally:
                with contextlib.redirect_stdout(io.StringIO()):
                    terminal.close()
            self.assertTrue(record.live_status['complete'])
            self.assertIsNone(record.status_provider)
            self.assertIn('完成', ''.join(text for _, text in terminal.fragments()))

    def test_running_command_preview_rolls_without_consuming_logs(self):
        from pathlib import Path
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import STARTUP_TIMEOUT, python_commands

        python_command = python_commands(self)
        terminal = Terminal(Redactor(), plain=True)
        with ProcessManager(Path.cwd(), lambda *a: True, lambda x: x, secrets=('hidden-key',)) as manager:
            terminal._processes = manager
            manager.on_started = terminal._track_job
            with contextlib.redirect_stdout(io.StringIO()):
                terminal.tool('run_command', {'command': 'test'})
            started = manager.run(python_command(
                "import time; print('first\\nsecond\\nthird',flush=True);time.sleep(20)"), yield_time_ms=0)
            job = manager._jobs[started['job_id']]
            with job.changed:
                self.assertTrue(job.changed.wait_for(lambda: job.total_bytes >= 18, STARTUP_TIMEOUT))
            cursor = job.poll_offset
            terminal.refresh_jobs()
            self.assertIn('first', ''.join(text for _, text in terminal.fragments()))
            manager._append(job, '\x1b[31mhidden-key\x1b[0m\r进度 50%\r进度 80%')
            job.last_output -= 31
            terminal.refresh_jobs()
            shown = ''.join(text for _, text in terminal.fragments())
            self.assertIn('进度 80%', shown)
            self.assertIn('无新输出', shown)
            self.assertIn('[REDACTED]', shown)
            for old in ('first', 'third', 'hidden-key', '\x1b'):
                self.assertNotIn(old, shown)
            self.assertEqual(job.poll_offset, cursor)
            self.assertIsNone(terminal.current_tool.result)
            self.assertNotIn('preview', manager.list_jobs()[0])

    def test_live_job_refresh_preserves_tool_result_and_completion_gate(self):
        import tempfile
        from pathlib import Path
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import STARTUP_TIMEOUT, python_commands
        python_command = python_commands(self)

        terminal = Terminal(Redactor(), plain=True)
        with tempfile.TemporaryDirectory() as root, ProcessManager(Path(root), lambda *a: True, lambda x: x) as manager:
            terminal._processes = manager
            manager.on_started = terminal._track_job
            with contextlib.redirect_stdout(io.StringIO()):
                terminal.tool('run_command', {'command': 'test'})
                result = manager.run(python_command('import time; time.sleep(0.3); raise SystemExit(3)'), yield_time_ms=0)
                terminal.result(result)
            record = terminal.events[0]
            terminal.refresh_jobs()
            self.assertIn('执行中', ''.join(text for _, text in terminal.fragments()))
            self.assertTrue(manager._jobs[result['job_id']].done.wait(STARTUP_TIMEOUT))
            terminal.refresh_jobs()
            shown = ''.join(text for _, text in terminal.fragments())
            self.assertIn('失败', shown)
            self.assertIn('exit 3', shown)
            self.assertEqual(record.result, result)
            self.assertEqual(manager.completion_blockers()[0]['status'], 'unobserved')
            self.assertIsNone(record.status_provider)
            manager.poll(result['job_id'])
            self.assertEqual(manager.completion_blockers(), [])

    def test_compact_polls_update_original_command_and_preserve_details(self):
        terminal = Terminal(Redactor(), plain=True)
        initial = {'job_id': 'job', 'ok': True, 'complete': False, 'status': 'running', 'output': 'first'}
        latest = {**initial, 'complete': True, 'status': 'completed', 'exit_code': 0, 'output': 'last'}
        with contextlib.redirect_stdout(io.StringIO()) as output:
            terminal.current_round = 2
            terminal.tool('run_command', {'command': 'command'})
            terminal.result(initial)
            terminal.fragments()
            terminal.current_round = 5
            terminal.usage({'input_tokens': 4651, 'output_tokens': 168})
            terminal.tool('poll_command', {'job_id': 'job'})
            terminal.result({**initial, 'output': ''})
            terminal.tool('poll_command', {'job_id': 'job'})
            terminal.result(latest)
            terminal.usage({'input_tokens': 5007, 'output_tokens': 33})
        compact = ''.join(text for _, text in terminal.fragments())
        for text in (output.getvalue(), compact):
            self.assertIn('第 2 轮后台任务 · 执行中', text)
            self.assertIn('第 2 轮后台任务 · 完成 · exit 0', text)
            self.assertNotIn('已有任务 command', text)
            self.assertNotIn('已有任务 job', text)
            self.assertEqual(text.count('last'), 1)
            self.assertEqual(text.count('本次请求用量'), 2)
            self.assertIn('输入 4,651', text)
            self.assertIn('输入 5,007', text)
        self.assertIn('Run command · 完成 · exit 0', compact)
        self.assertEqual(terminal.events[0].result, initial)
        terminal.toggle_details()
        detailed = ''.join(text for _, text in terminal.fragments())
        self.assertEqual(detailed.count('已有任务 command'), 2)
        self.assertIn('first', detailed)

    def test_compact_explicit_checks_and_log_reads_stay_visible(self):
        terminal = Terminal(Redactor(), plain=True)
        running = {'job_id': 'job', 'ok': True, 'complete': False, 'status': 'running'}
        with contextlib.redirect_stdout(io.StringIO()):
            terminal.tool('run_command', {'command': 'make'})
            terminal.result(running)
            for mode in ('output', 'immediate', 'completion'):
                terminal.tool('poll_command', {'job_id': 'job', 'wait': mode})
                terminal.result(running)
        text = ''.join(text for _, text in terminal.fragments())
        self.assertIn('查看任务输出 make', text)
        self.assertIn('检查已有任务 make', text)
        self.assertIn('等待已有任务 make', text)

    def test_restored_automatic_poll_uses_original_command_and_directory(self):
        terminal = Terminal(Redactor(), plain=True)
        messages = []
        for key, name, args, done in [
            ('run', 'run_command', {'command': 'make test', 'cwd': 'src'}, False),
            ('runtime_1', 'poll_command', {'job_id': 'ab1234'}, True),
        ]:
            function = {'name': name, 'arguments': json.dumps(args)}
            messages.append({'role': 'assistant', 'tool_calls': [{'id': key, 'function': function}]})
            result = {'job_id': 'ab1234', 'ok': True, 'complete': done, 'exit_code': 0 if done else None}
            messages.append({'role': 'tool', 'tool_call_id': key, 'content': json.dumps(result)})
        terminal.restore(messages)
        text = ''.join(text for _, text in terminal.fragments())
        self.assertNotIn('自动收集任务结果', text)
        terminal.toggle_details()
        text = ''.join(text for _, text in terminal.fragments())
        self.assertIn('自动收集任务结果 make test · src · 完成 · exit 0', text)
        self.assertNotIn('任务结果 ab1234', text)
        self.assertEqual(terminal.events[-1].args, {'job_id': 'ab1234'})

    def test_work_summary_shows_duration_and_local_end_timestamp(self):
        terminal = Terminal(Redactor(), plain=True)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            terminal.work_summary(125)
        self.assertIn('工作用时 2分05秒', output.getvalue())
        self.assertRegex(output.getvalue(), r'结束于 \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}')

    def test_usage_totals_and_visible_per_call_counts(self):
        terminal = Terminal(Redactor(), plain=True)
        terminal.context_provider = lambda: (64000, 256000)
        with contextlib.redirect_stdout(io.StringIO()):
            terminal.usage({'prompt_tokens': 100, 'completion_tokens': 30,
                            'prompt_tokens_details': {'cached_tokens': 60},
                            'completion_tokens_details': {'reasoning_tokens': 20}})
            terminal.usage({'input_tokens': 50, 'output_tokens': 10,
                            'input_tokens_details': {'cached_tokens': 0},
                            'output_tokens_details': {'reasoning_tokens': 0}})
        self.assertEqual(terminal.local_usage, {'prompt': 150, 'cached': 60,
                                           'completion': 40, 'reasoning': 20})
        self.assertIn('25.0%', terminal.statistics())
        self.assertIn('64,000/256,000', terminal.statistics())
        text = ''.join(text for _, text in terminal.fragments())
        self.assertEqual(text.count('本次请求用量'), 2)
        self.assertIn('输入 100（缓存 60） · 输出 30（推理 20）', text)
        self.assertIn('输入 50（缓存 0） · 输出 10（推理 0）', text)

    @unittest.skipUnless(importlib.util.find_spec('prompt_toolkit'), 'requires enhanced terminal')
    def test_footer_compacts_token_counts_but_status_keeps_exact_usage(self):
        from miniagent.terminal_layout import short_tokens
        from prompt_toolkit.utils import get_cwidth
        for value, expected in [(0, '0'), (999, '999'), (1000, '1K'), (1234, '1.23K'),
                                (12500, '12.5K'), (999949, '999.9K'), (999950, '1M'),
                                (1000000, '1M'), (1234567, '1.23M'), (12300000, '12.3M')]:
            self.assertEqual(short_tokens(value), expected)
        ui = Terminal(Redactor(), plain=True)
        ui.usage_provider = lambda: dict(prompt=1200000, completion=34567, cached=10000,
                                         reasoning=1234, sent_bytes=2048, received_bytes=1024)
        wide = ui.statistics(columns=120).splitlines()[1]
        self.assertEqual(wide, '累计 1.23M tokens · 输入 1.2M · 输出 34.6K · 缓存 10K · 推理 1.23K · 流量 3.0 KiB')
        for width in (20, 40, 60, 80):
            line = ui.statistics(columns=width).splitlines()[1]
            self.assertIn('累计 1.23M', line)
            self.assertLessEqual(get_cwidth(line), width)
        self.assertIn('本会话累计 1,234,567', ui.statistics(include_compression=True))
        ui.usage_provider = lambda: dict(prompt=1234, completion_missing=True, partial_history=True)
        self.assertIn('恢复后累计 1.23K+未知', ui.statistics(columns=40))

    def test_traffic_follows_token_totals_without_extra_row(self):
        ui = Terminal(Redactor(), plain=True)
        self.assertNotIn('流量', ui.statistics())
        ui.usage_provider = lambda: dict(sent_bytes=2**30, received_bytes=2**20)
        context, totals = ui.statistics().splitlines()
        self.assertNotIn('流量', context)
        self.assertTrue(totals.endswith(' · 流量 1.00 GiB（↑ 1.00 GiB · ↓ 1.00 MiB）'))
        self.assertIn(totals, ui.statistics(include_compression=True))

    def test_missing_usage_is_unknown_and_context_cannot_be_negative(self):
        terminal = Terminal(Redactor(), plain=True)
        terminal.context_provider = lambda: (300000, 256000)
        with contextlib.redirect_stdout(io.StringIO()):
            terminal.usage({})
            terminal.usage({'prompt_tokens': 12, 'completion_tokens': 5})
        terminal.window_provider = lambda: 300000
        terminal.compaction_count = lambda: 3
        self.assertIn('已压缩 3 次', terminal.statistics(columns=100))
        self.assertIn('300,000/256,000', terminal.statistics())
        self.assertIn('配置窗口 300,000', terminal.statistics(include_compression=True))
        self.assertIn('距自动压缩 ≈0 tokens', terminal.statistics())
        self.assertIn('输入 12+未知', terminal.statistics())
        self.assertIn('输入 12（缓存 未知） · 输出 5（推理 未知）',
                      ''.join(text for _, text in terminal.fragments()))

    def test_body_and_tool_counts_survive_restore_and_folding(self):
        terminal = Terminal(Redactor(), plain=True)
        body = 'abc' * 10
        result = {'ok': True, 'diff': '+' * 500}
        with contextlib.redirect_stdout(io.StringIO()):
            terminal.user(body)
            terminal.stream(body)
            terminal.end_stream()
            terminal.tool('apply_patch', {})
            terminal.result(result)
        def transcript():
            return ''.join(text for _, text in terminal.fragments())
        for restored in (False, True):
            if restored:
                terminal.restore([{'role': 'user', 'content': body},
                                  {'role': 'assistant', 'content': body, 'tool_calls': [
                                      {'id': 'id', 'function': {'name': 'apply_patch', 'arguments': '{}'}}]},
                                  {'role': 'tool', 'tool_call_id': 'id', 'content': json.dumps(result)}])
            self.assertIn('结果 ≈4 tokens', transcript())
            self.assertNotIn('用户正文', transcript())
            terminal.toggle_details()
            self.assertIn('结果 ≈4 tokens', transcript())
            self.assertIn('用户正文 ≈10 tokens', transcript())
            self.assertIn('回复正文 ≈10 tokens', transcript())
            terminal.toggle_details()

    def test_redirected_output_preserves_supported_text_and_transcript(self):
        for encoding in ('gbk', 'ascii', 'cp1252', 'utf-8'):
            terminal = Terminal(Redactor(), plain=True)
            terminal.tty = True  # Interactive stdin with redirected stdout replays history.
            raw = io.BytesIO()
            with self.subTest(encoding=encoding), io.TextIOWrapper(raw, encoding, newline='') as stream:
                with contextlib.redirect_stdout(stream):
                    terminal.user('中文 • 😀')
                    terminal.restore([{'role': 'user', 'content': '中文 • 😀'}])
                expected = '› 中文 • 😀\n\n'
                self.assertEqual(raw.getvalue(), (expected * 2).encode(encoding, 'backslashreplace'))
                self.assertEqual(''.join(text for _, text in terminal.fragments()), expected)
                self.assertEqual(stream.errors, 'strict')

    def test_message_spacing_in_live_and_restored_transcripts(self):
        terminal = Terminal(Redactor(), plain=True)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            terminal.user('hello')
            terminal.stream('answer')
            terminal.end_stream()
        self.assertEqual(output.getvalue(), '› hello\n\nanswer\n\n')
        terminal.restore([{'role': 'user', 'content': 'hello'},
                          {'role': 'assistant', 'content': 'answer'}])
        self.assertEqual(''.join(text for _, text in terminal.fragments()),
                         '› hello\n\nanswer\n\n')

    def test_enhanced_markdown_stream_and_restore_but_plain_keeps_source(self):
        terminal = Terminal(Redactor(), plain=True)
        terminal.editor = object()
        terminal.stream('**重')
        self.assertEqual(terminal.fragments(), [('', '**重')])
        terminal.stream('点**\n`**code**`')
        self.assertIn(('class:md.strong', '重点'), terminal.fragments())
        self.assertIn(('', '`**code**`'), terminal.fragments())
        terminal.end_stream()
        self.assertIn(('class:md.code', '**code**'), terminal.fragments())
        finished = terminal.fragments()
        source = '**重点**\n`**code**`'
        terminal.restore([{'role': 'assistant', 'content': source}])
        self.assertEqual(terminal.fragments(), finished)
        terminal.editor = None
        terminal.restore([{'role': 'assistant', 'content': source}])
        self.assertEqual(''.join(text for _, text in terminal.fragments()), source + '\n\n')

    def test_stream_releases_text_immediately_and_redacts_every_split(self):
        key = "sk-abcdefghijklmnop1234567890"
        for index in range(1, len(key)):
            stream = StreamRedactor(Redactor(key))
            self.assertEqual(stream.feed("hello world!"), "hello world!")
            first = stream.feed(key[:index])
            second = stream.feed(key[index:] + " done")
            result = first + second + stream.feed("", final=True)
            self.assertEqual(result, "[REDACTED] done")

    def test_tool_stream_updates_enhanced_preview_and_removes_it_on_commit(self):
        terminal = Terminal(Redactor("tool-secret"), plain=True)
        terminal.editor = object()  # Exercise the enhanced-only preview path.
        terminal.tool_stream({'index': 0, 'id': 'call', 'name': 'run_command',
                              'arguments': '{"command":"tool-'})
        self.assertNotIn('"command"', ''.join(text for _, text in terminal.fragments()))
        terminal.tool_stream({'index': 0, 'id': 'call', 'name': 'run_command',
                              'arguments': '{"command":"tool-secret"}'})
        shown = ''.join(text for _, text in terminal.fragments())
        self.assertIn('生成中', shown)
        self.assertIn('[REDACTED]', shown)
        self.assertNotIn('tool-secret', shown)
        self.assertEqual(len(terminal.events), 1)
        terminal.discard_tool_stream()
        self.assertEqual(terminal.events, [])
        self.assertEqual(terminal.fragments(), [])

    def test_deepseek_thinking_redacts_folds_and_restores_once(self):
        ui = Terminal(Redactor("sensitive-key"), plain=True)
        ui.editor = object()
        def screen():
            return "".join(text for _, text in ui.fragments())
        ui.begin_request()
        ui.reasoning_delta("start\nstep sensitive-")
        self.assertIn("思考过程", screen())
        self.assertNotIn("sensitive-", screen())
        ui.reasoning_delta("key")
        self.assertIn("[REDACTED]", screen())
        ui.set_thinking(False)
        ui.end_request()
        ui.usage({"output_tokens_details": {"reasoning_tokens": 3}})
        self.assertNotIn("未收到公开摘要", screen())
        self.assertIn("step [REDACTED]", screen())
        ui.restore([{"role": "assistant", "deepseek_thinking": True,
                     "reasoning_content": "start\nstep sensitive-key", "content": "answer"},
                    {"role": "assistant", "deepseek_thinking": False, "reasoning_content": "not-visible", "content": "other"}])
        self.assertIn("• 思考过程", screen())
        self.assertIn("step [REDACTED]", screen())
        ui.toggle_details()
        self.assertEqual(screen().count("step [REDACTED]"), 1)
        self.assertNotIn("not-visible", screen())

    def test_summary_folds_stays_expandable_and_survives_restore(self):
        terminal = Terminal(Redactor("hidden-key"), plain=True)
        terminal.editor = object()
        def shown():
            return ''.join(text for _, text in terminal.fragments())
        terminal.begin_request()
        terminal.summary_delta("first\nsecond\nthird\nmiddle\nextra\ntail1\ntail2\nfourth hidden-")
        self.assertNotIn("hidden-", shown())
        self.assertIn("first", shown())
        self.assertNotIn("middle", shown())
        self.assertEqual([s[4:] for s in shown().splitlines() if s.startswith('  │ ')],
                         ['first', 'second', 'third', '…', 'tail1', 'tail2', 'fourth'])
        terminal.summary_delta("key")
        terminal.toggle_details()
        self.assertIn("first", shown())
        terminal.stream("answer")
        self.assertIn("fourth [REDACTED]", shown())
        terminal.toggle_details()
        self.assertIn("• 思考摘要", shown())
        self.assertIn("fourth [REDACTED]", shown())
        self.assertIn("first", shown())
        self.assertNotIn("middle", shown())
        self.assertEqual([s[4:] for s in shown().splitlines() if s.startswith('  │ ')],
                         ['first', '…', 'fourth [REDACTED]'])
        duration = terminal.finish_summary()
        terminal.end_request()
        terminal.end_stream()
        terminal.restore([{"role": "assistant", "reasoning_summary": "first\nsecond",
                           "summary_seconds": duration, "content": "answer"}])
        self.assertIn("• 思考摘要", shown())
        terminal.toggle_details()
        self.assertIn("second", shown())

    def test_parallel_tools_share_one_visible_usage_record(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        ui.begin_request()
        for command in ('one', 'two'):
            ui.tool('run_command', {'command': command})
            ui.result({'ok': True, 'output': 'a\nb\nc\nd'})
        ui.end_request()
        ui.usage({'input_tokens': 100, 'output_tokens': 2})
        for event in ui.events:
            if event is not ui.events[-1]:
                ui.toggle_record(event)
            else:
                ui.toggle_details()
            text = ''.join(t for _, t in ui.fragments())
            self.assertEqual(text.count('本次请求用量'), 1)
            self.assertLess(text.index('Run two'), text.index('本次请求用量'))

    def test_request_usage_stays_visible_when_toggling_thought(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()

        def screen():
            return ''.join(text for _, text in ui.fragments())

        ui.begin_request()
        ui.finish_summary('first\nsecond\nthird\nmiddle\nextra\ntail1\ntail2\nfourth')
        ui.stream('reply')
        ui.end_request()
        ui.end_stream()
        ui.usage({'input_tokens': 123, 'output_tokens': 6})
        thought, reply, _ = ui.events
        self.assertIn('first', screen())
        self.assertNotIn('middle', screen())
        self.assertEqual(screen().count('输入 123'), 1)
        self.assertIn('s · ≈2 tokens', screen())
        ui.toggle_record(thought)
        self.assertIn('middle', screen())
        self.assertEqual(screen().count('输入 123'), 1)
        self.assertFalse(reply.expanded)
        ui.toggle_details()
        self.assertEqual(screen().count('输入 123'), 1)
        ui.toggle_details()
        ui.toggle_record(thought)
        self.assertIn('first', screen())
        self.assertNotIn('middle', screen())
        self.assertIn('输入 123', screen())

    def test_table_reflows_when_width_changes_after_stream(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        ui.stream('| 项目 | 情况 |\n|---|---|\n| 机型 | Acer')
        ui.stream(' SFA16‑71（x64），BIOS 1.00 / 2025‑04 |')
        ui.end_stream()
        wide = ''.join(t for _, t in ui.fragments(width=80))
        narrow = ''.join(t for _, t in ui.fragments(width=20))
        self.assertNotIn('|---', wide)
        self.assertIn('BIOS 1.00 / 2025‑04', wide)
        self.assertGreater(narrow.count('\n'), wide.count('\n'))
        self.assertEqual(wide, ''.join(t for _, t in ui.fragments(width=80)))

    def test_parallel_previews_promoted_by_id_and_partial_call_marked(self):
        terminal = Terminal(Redactor(), plain=True)
        terminal.editor = object()
        for i in (1, 0):
            terminal.tool_stream({"index": i, "id": str(i), "name": "read_file", "arguments": '{"path":'})
        records = list(terminal.events)
        terminal.discard_tool_stream(keep_ids=["0", "1"])
        terminal.tool("read_file", {"path": "a"}, call_id="0")
        self.assertIs(terminal.current_tool, records[1])
        terminal.result({"ok": True, "content": "text"})
        terminal.discard_tool_stream(interrupted=True)
        self.assertTrue(records[0].interrupted)
        self.assertEqual(len(terminal.events), 2)
        terminal.toggle_details()
        self.assertIn('已接收参数', ''.join(text for _, text in terminal.fragments()))

    def test_tool_stream_is_not_printed_in_plain_mode(self):
        terminal = Terminal(Redactor(), plain=True)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            terminal.tool_stream({'index': 0, 'name': 'read_file',
                                  'arguments': '{"path":"x.py"}'})
        self.assertEqual(terminal.events, [])
        self.assertEqual(output.getvalue(), '')

    def test_stream_non_sk_key_and_incomplete_normal_text(self):
        stream = StreamRedactor(Redactor("private-key-with-prefix"))
        self.assertEqual(stream.feed("private-key"), "")
        self.assertEqual(stream.feed("-with-prefix"), "[REDACTED]")
        self.assertEqual(stream.feed("books"), "books")
        self.assertEqual(stream.feed(" s"), " ")
        self.assertEqual(stream.feed("", final=True), "s")

    def test_failed_command_displays_exit_code_and_actual_output(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            Terminal(Redactor(), plain=True).result({"ok": False, "exit_code": 1, "output": "AssertionError: expected 5"})
        self.assertIn("AssertionError", output.getvalue())
        self.assertIn("1", output.getvalue())

    def test_plain_multiline_and_paste(self):
        terminal = Terminal(Redactor(), plain=True)
        with patch("builtins.input", side_effect=["first\\", "second"]):
            self.assertEqual(terminal.read(), "first\nsecond")
        with patch("builtins.input", side_effect=["/paste", "first", "", "second", "/end"]):
            self.assertEqual(terminal.read(), "first\n\nsecond")

    def test_noninteractive_approval_denies_but_trust_displays_details(self):
        terminal = Terminal(Redactor(), approval='ask', plain=True)
        terminal.tty = False
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(terminal.approve("shell", "python test.py"))
        terminal.approval = "trust"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertTrue(terminal.approve("shell", "python test.py"))
        self.assertIn("python test.py", output.getvalue())

    def test_terminal_escape_sequences_removed(self):
        self.assertEqual(terminal_text("\x1b[31mred\x1b[0m\x07"), "red")
        self.assertEqual(terminal_text("\x1b]0;untrusted title\x07safe"), "safe")
        self.assertEqual(terminal_text("\x9b31mtext\x9c"), "31mtext")

    def test_remembered_approval_matches_full_command_and_cwd_only(self):
        terminal = Terminal(Redactor(), approval='ask', plain=True)
        terminal.tty = True
        original = 'cwd: C:/project\ncommand: python test.py'
        with contextlib.redirect_stdout(io.StringIO()), patch('builtins.input', side_effect=['a', 'n', 'n']) as ask:
            self.assertTrue(terminal.approve('shell', original))
            self.assertTrue(terminal.approve('shell', original))
            self.assertFalse(terminal.approve('shell', original + ' --other'))
            self.assertFalse(terminal.approve('shell', original.replace('C:/project', 'C:/elsewhere')))
        self.assertEqual(ask.call_count, 3)
        terminal.approval = 'read-only'
        self.assertFalse(terminal.approve('shell', original))
        terminal.approval = 'ask'
        terminal.approval_rules.clear()
        with contextlib.redirect_stdout(io.StringIO()), patch('builtins.input', return_value='n'):
            self.assertFalse(terminal.approve('shell', original))

    def test_redacted_commands_and_file_edits_cannot_be_remembered(self):
        terminal = Terminal(Redactor(), approval='ask', plain=True)
        terminal.tty = True
        with contextlib.redirect_stdout(io.StringIO()), patch('builtins.input', return_value='a'):
            self.assertFalse(terminal.approve('shell', 'echo [REDACTED]'))
            self.assertFalse(terminal.approve('file', 'diff'))
        self.assertEqual(terminal.approval_rules, set())

    def test_restore_suppresses_deferred_final_draft(self):
        terminal = Terminal(Redactor(), plain=True)
        terminal.restore([{'role': 'assistant', 'phase': 'final_answer',
                           'content': 'Premature success', 'completion_deferred': True}])
        self.assertNotIn('Premature success', ''.join(text for _, text in terminal.fragments()))

    def test_restored_invalid_tool_arguments_can_be_viewed(self):
        terminal = Terminal(Redactor(), plain=True)
        terminal.restore([
            {"role": "assistant", "tool_calls": [{"id": "bad", "function": {"name": "read_file", "arguments": "[]"}}]},
            {"role": "tool", "tool_call_id": "bad", "content": '{"ok":false,"error":"arguments must be an object"}'},
        ])
        self.assertIn("arguments must be an object", "".join(text for _, text in terminal.fragments()))
        terminal.toggle_details()
        self.assertIn("arguments", "".join(text for _, text in terminal.fragments()))

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
    def test_enhanced_source_selection_and_configuration_input(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from miniagent.config import Config
        from miniagent.settings import select_source
        from unittest.mock import Mock

        with create_pipe_input() as pipe, contextlib.ExitStack() as cleanup:
            def factory(**kwargs):
                return PromptSession(input=pipe, output=DummyOutput(), **kwargs)

            with patch("sys.stdin.isatty", return_value=True), patch(
                    "prompt_toolkit.PromptSession", side_effect=factory):
                terminal = Terminal(Redactor())
            cleanup.callback(terminal.close)
            preferences = Mock()
            preferences.config.return_value = Config(provider="openai")
            send_after_prompt(terminal, pipe, "\x1b[B\r", "  https://example.com:8444/  \r",
                              "\r", "\x03", "\x04", "continue\r")
            config = select_source(terminal, preferences, Config())
            self.assertEqual(config.endpoint, "https://example.com:8444/v1/chat/completions")
            self.assertEqual(terminal.ask("default"), "")
            with self.assertRaises(KeyboardInterrupt):
                terminal.ask("cancel")
            with self.assertRaises(EOFError):
                terminal.ask("exit")
            self.assertEqual(list(terminal.editor.history.get_strings()), [])
            self.assertEqual(terminal.events, [])
            self.assertEqual(terminal.read(), "continue")

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "Optional terminal extra is not installed")
    def test_enhanced_multiline_interrupt_and_return_to_input(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        with create_pipe_input() as pipe, contextlib.ExitStack() as cleanup:
            def factory(**kwargs):
                return PromptSession(input=pipe, output=DummyOutput(), **kwargs)

            with patch("sys.stdin.isatty", return_value=True), patch("prompt_toolkit.PromptSession", side_effect=factory):
                terminal = Terminal(Redactor())
            cleanup.callback(terminal.close)
            self.assertTrue(terminal.editor.show_frame)
            self.assertEqual(terminal.editor.app.layout.current_window.style, 'class:input')
            send_after_prompt(terminal, pipe, "first\x1b\rsecond\r", "\x03", "continue\r", "\x04")
            self.assertEqual(terminal.read(), "first\nsecond")
            with self.assertRaises(EOFError):
                terminal.read()
            self.assertEqual(terminal.read(), "continue")
            with self.assertRaises(EOFError):
                terminal.read()

    def test_task_timer_and_round_usage_display(self):
        from miniagent.terminal_app import _timing_suffix
        from miniagent.transcript import format_duration

        self.assertEqual(format_duration(9), '9s')
        self.assertEqual(format_duration(125), '2m05s')
        self.assertEqual(format_duration(3665), '1h01m05s')
        self.assertEqual(_timing_suffix(5, 5), ' · 任务累计 5s')
        self.assertEqual(_timing_suffix(5, 65), ' · 5s · 任务累计 1m05s')
        self.assertEqual(_timing_suffix(None, 70), ' · 任务累计 1m10s')

        ui = Terminal(Redactor(), plain=True)
        ui.set_task_timer(125.0, running=False)
        self.assertNotIn('任务累计', ui.statistics())
        self.assertIn('本会话累计', ui.statistics())
        self.assertEqual(_timing_suffix(None, ui.task_elapsed_seconds()), ' · 任务累计 2m05s')
        ui.usage({'prompt_tokens': 10, 'completion_tokens': 5}, round_number=4)
        text = ''.join(t for _, t in ui.fragments())
        self.assertIn('第 4 轮 · 本次请求用量', text)
        ui.usage({'prompt_tokens': 10, 'completion_tokens': 5}, compact=True, round_number=4)
        text = ''.join(t for _, t in ui.fragments())
        self.assertIn('压缩请求用量', text)
        self.assertNotIn('第 4 轮 · 压缩请求用量', text)


if __name__ == "__main__":
    unittest.main()
