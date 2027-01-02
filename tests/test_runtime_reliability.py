"""End-to-end tool paths for long turns, transient file locks and streaming stalls."""
from collections import Counter, defaultdict
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import budget, performance, shell_info
from miniagent.activity import Activity
from miniagent.sessions import Session, truncate_title
from miniagent.tool_metrics import ToolMetrics, metrics_report
from miniagent.tools.messaging import SessionChannel
from tests.process_fixtures import python_commands
from tests.test_core import call, completion
from tests.test_tool_improvements import ToolCase


class RuntimeTests(ToolCase):
    def test_short_checkpoint_title_needs_no_terminal_import(self):
        with patch('miniagent.sessions.get_cwidth', side_effect=AssertionError('terminal import')):
            self.assertEqual(truncate_title('a' * 24), 'a' * 24)
            self.assertEqual(truncate_title(' 中 ' * 3), '中 中 中')
            self.assertEqual(truncate_title('中' * 12), '中' * 12)
        self.assertEqual(truncate_title('中' * 13), '中' * 11 + '…')

    def test_git_page_is_normalized_before_approval_not_replayed(self):
        self.manager.shell = 'powershell.exe'
        self.approve.return_value = False
        command = 'git grep -n "abc|def" | Select-Object -First 2'
        with patch.object(self.manager, '_launch') as launch:
            result = self.call('run_command', command=command)
            self.assertFalse(result['ok'])
            self.assertIn(command + ' -Wait', self.approve.call_args.args[1])
            launch.assert_not_called()
        batch = ('git status | select -first 3', 'git grep x | Select-Object -First 2')
        self.assertEqual(shell_info.prepare_commands('pwsh', batch), tuple(s + ' -Wait' for s in batch))
        self.assertEqual(shell_info.prepare_commands('sh', batch), batch)
        self.assertEqual(shell_info.prepare_commands('pwsh', batch, sudo=True), batch)
        mixed = "Get-Content a | select -First 1; git grep 'a;b' -- src | select -First 2; git status"
        self.assertEqual(shell_info.prepare_commands('pwsh', (mixed,)),
                         (mixed.replace('-First 2;', '-First 2 -Wait;'),))
        for command in ('Get-Content a | Select-Object -First 3', 'git grep "x | select -first 3"',
                        'git grep x; Get-ChildItem | select -first 1', '# git grep x | select -First 1',
                        'git grep x | Select-Object -Last 2', 'git log -n 2', "echo 'git grep x | select -First 1'"):
            self.assertEqual(shell_info.prepare_commands('pwsh', (command,)), (command,))
        for command in ('python -V | select -first 1', 'git grep abc | select -First 1 -Wait',
                        "echo 'x;git log | select -First 3;'", 'git grep $x | select -first 1',
                        '# text; git log | select -first 1', 'git grep x | select -first 3; echo `;'):
            self.assertEqual(shell_info.prepare_commands('pwsh', (command,)), (command,))

    def test_live_task_can_cross_original_deadline_but_not_change_permissions(self):
        py = python_commands(self)
        job = self.call('run_command', command=py('import time; time.sleep(1.3); print(42)'),
                        timeout=1, background=True)['job_id']
        self.tools.permission_mode = lambda: 'read-only'
        self.assertEqual(self.call('poll_command', job_id=job, total_timeout=10)['error_code'], 'PERMISSION_DENIED')
        self.tools.permission_mode = lambda: 'default'
        for args in (dict(total_timeout=1), dict(total_timeout=86401), dict(total_timeout=5, wait='output')):
            self.assertFalse(self.call('poll_command', job_id=job, **args)['ok'])
        extended = self.call('poll_command', job_id=job, total_timeout=15)
        self.assertTrue(extended['extended'])
        self.assertFalse(extended['complete'])
        self.assertEqual(budget._command_observation(extended)['timeout'], 15)
        exited = self.call('poll_command', job_id=job)
        self.assertTrue(exited['ok'], exited)
        self.assertIn('42', exited['output'])
        self.assertFalse(self.call('poll_command', job_id=job, total_timeout=25)['ok'])
        self.assertFalse(self.call('poll_command', job_id='missing', total_timeout=25)['ok'])

    def test_resume_without_compaction_warns_once_and_never_replays(self):
        session = Session(self.root, 'custom', 'fake', save=False)
        self.tools.bind_session(session)
        session.append(dict(role='user', content='test'))
        session.append(completion(None, [call('cmd', '{}', 'run_command')])['choices'][0]['message'])
        session.append(dict(role='tool', tool_call_id='cmd', content=json.dumps(
            dict(ok=True, job_id='012345abcdef', complete=False, output='not for reminder'))))
        channel = SessionChannel(session, Mock(), self.tools)
        messages = []
        with patch.object(self.manager, 'run') as run:
            for _ in range(2):
                channel.inject(messages, lambda _: True)
            run.assert_not_called()
        self.assertEqual(len(messages), 1)
        self.assertIn('last_seen_running', messages[0]['content'])
        self.assertNotIn('not for reminder', messages[0]['content'])
        self.assertIn('archive_ref', self.call('read_tool_result', tool_call_id='missing')['next_action'])

    def test_temporary_file_lock_and_changed_original(self):
        real = os.replace
        denied = PermissionError('busy')
        denied.winerror = 5
        self.path.write_bytes(b'old')
        for change in (False, True):
            attempts = []

            def replace(source, target):
                if target == self.path:
                    attempts.append(source)
                    if len(attempts) == 1:
                        if change:
                            self.path.write_bytes(b'peer')
                        raise denied
                real(source, target)

            with patch('miniagent.tools.files.os.replace', replace):
                if change:
                    result = self.call('write_file', path='sample.txt', content='wrong')
                    self.assertEqual(result['error_code'], 'EDIT_CONFLICT')
                    self.assertEqual(self.path.read_bytes(), b'peer')
                    self.assertEqual(len(attempts), 1)
                else:
                    result = self.call('edit_file', path='sample.txt', edits=[dict(old_text='old', new_text='new')])
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(self.path.read_bytes(), b'new')
                    self.assertEqual(len(attempts), 2)
            self.assertFalse(attempts[0].exists())

    def test_persistent_lock_is_bounded_and_never_overwrites(self):
        self.path.write_bytes(b'original')
        denied = PermissionError('busy')
        denied.winerror = 32
        with patch('miniagent.tools.files.os.replace', side_effect=denied) as replace:
            result = self.call('write_file', path='sample.txt', content='wrong')
        self.assertEqual(result['error_code'], 'IO_ERROR')
        self.assertEqual(replace.call_count, 4)
        self.assertEqual(self.path.read_bytes(), b'original')
        self.assertFalse(list(self.root.glob('.miniagent-edit-*')))

    def test_no_growth_is_not_a_failed_poll(self):
        rows = defaultdict(Counter)
        metrics = ToolMetrics(rows, {})
        for name, size, output in [('run_command', 2, 'ab'), ('poll_command', 2, 'ab'),
                                   ('poll_command', 2, ''), ('poll_command', 4, 'cd')]:
            metrics.observe({}, dict(name=name, outcome='ok'),
                            dict(job_id='a', complete=False, total_bytes=size, output=output))
        self.assertIn('日志未增长 2 · 其中空返回 1', '\n'.join(metrics_report(rows)))
        self.assertEqual(rows['jobs']['pending'], 1)

    def test_wire_bytes_do_not_reset_stream_progress(self):
        activity = Activity()
        with patch('miniagent.activity.monotonic', return_value=0) as now:
            activity.attempt()
            now.return_value = 121
            activity.receive(12000)
            self.assertIn('未见首个输出', activity.label())
            activity.delta('tool', 'text')
            self.assertNotIn('暂停', activity.label())
            now.return_value = 242
            activity.receive(15000)
            self.assertIn('121s 无新增输出', activity.label())
            activity.waiting_tail()
            self.assertNotIn('无新增输出', activity.label())

    def test_output_gaps_survive_session_validation(self):
        session = SimpleNamespace(messages=[], data={'messages': []})
        with patch('miniagent.performance.monotonic', return_value=0) as now:
            def respond():
                now.return_value = 2
                performance.event(output=True)
                now.return_value = 100
                performance.event()
                now.return_value = 127
                performance.event(output=True)
                now.return_value = 130
                return completion()
            performance.complete(session, SimpleNamespace(complete=respond), 'work')
        performance.validate(session.data)
        row = session.data['request_metrics']['0'][0]
        self.assertEqual((row['last_output_ms'], row['max_output_gap_ms']), (127000, 125000))
        self.assertIn('≥120s 的请求 1', '\n'.join(performance.report(session.data)))
