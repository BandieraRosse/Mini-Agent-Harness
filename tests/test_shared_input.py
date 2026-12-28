"""One saved writer, multiple terminal submitters, no keyboard forwarding."""
from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch

from miniagent import shared_input
from miniagent.terminal_channel import connect, private_address
from tests.storage_case import StorageCase


class SharedInputTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.root = Path(os.environ['MINIAGENT_HOME']) / 'workspace'
        self.root.mkdir()
        self.owner = self.terminal_app(self.root, '--ask')
        self.owner.session.append(dict(role='user', content='initial'))
        self.identifier = self.owner.session.data['id']
        self.path = shared_input._endpoint(self.owner.session)
        self.ui = self.owner.ui
        self.ui._pending_queue.delay = 0

    def run_owner(self, work):
        def run(action, **kwargs):
            return self.ui.interactive_action(action, None, None, True, lambda: None)
        with patch.object(self.owner, 'connect'), patch.object(self.ui, 'editor', True), \
                patch.object(self.ui, 'run_action', run), patch.object(self.owner.agent, 'run', side_effect=work):
            self.owner.run_task('running')
        self.assertFalse(self.path.exists())

    def test_real_process_and_idle_window_share_the_queue_without_competing_writes(self):
        self.owner.manager.idle()
        other = self.terminal_app(self.root, '--resume', self.identifier)
        self.assertTrue(other.session.shared)

        def work(*args, **kwargs):
            self.owner.agent._begin_turn('running', None)
            before = self.owner.session.path.read_bytes()
            self.ui._pending_queue.enqueue('local')
            with patch.object(other, 'connect', side_effect=AssertionError('second model request')):
                other.handle_input('second window')
            child = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'miniagent', '--no-update-check',
                                    '--plain', '-C', str(self.root), '--ask', '--resume', self.identifier],
                                   input='第三窗口\n/quit\n', capture_output=True, encoding='utf-8', timeout=15)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertIn('已在执行窗口排队', child.stdout)
            self.assertEqual(self.owner.session.path.read_bytes(), before)
            self.assertEqual(len(self.owner.session.messages), 2)
            self.assertTrue(self.owner.agent._append_pending_inputs())
            self.assertFalse(self.owner.agent._append_pending_inputs())
            self.assertEqual([m['content'] for m in self.owner.session.messages],
                             ['initial', 'running', 'local', 'second window', '第三窗口'])
            self.assertTrue(all(m['role'] == 'user' for m in self.owner.session.messages))
        self.run_owner(work)
        self.owner.manager.idle()
        other.manager.prepare_write()
        self.assertEqual(other.session.messages, self.owner.session.messages)

    def test_modes_explicit_view_prompts_and_approval_are_not_forwarded(self):
        other = self.terminal_app(self.root, '--resume', self.identifier)
        viewer = self.terminal_app(self.root, '--view', self.identifier)
        def work(*args, **kwargs):
            with self.assertRaisesRegex(ValueError, '只读'):
                viewer.handle_input('not allowed')
            with self.assertRaisesRegex(ValueError, '只读'):
                other.handle_input('/sudo')
            with patch.object(other.ui, 'approval', 'read-only'), self.assertRaisesRegex(ValueError, '权限模式'):
                other.handle_input('no upgrade')
            for field, value in [('_approval', {}), ('_request', {}), ('_stopping', True),
                                 ('detached', True), ('_cancel_event', threading.Event())]:
                with self.subTest(field=field), patch.object(self.ui, field, value), self.assertRaises(ValueError):
                    other.handle_input('preserved')
            self.assertEqual(other.ui.draft, 'preserved')
            self.assertFalse(self.ui.has_pending_inputs())
        self.run_owner(work)
        with self.assertRaisesRegex(ValueError, '只读查看'):
            other.handle_input('no longer listening')

    def test_receiver_checks_target_and_rejects_commands_even_for_authenticated_client(self):
        def work(*args, **kwargs):
            address = private_address(self.path)
            for identifier, text in [('wrong', 'task'), (self.identifier, '  /sudo once'),
                                     (self.identifier, '  '), (self.identifier, 'x' * 256001)]:
                with closing(connect(address)) as peer:
                    peer.send('followup', [identifier, self.ui.approval, text])
                    self.assertNotEqual(peer.receive()[0], 'queued')
            self.assertFalse(self.ui.has_pending_inputs())
        self.run_owner(work)
