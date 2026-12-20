"""Connection state drives the enhanced terminal's exit timer."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent.lifecycle import TerminalPolicy, foreground_terminal


@patch.dict(os.environ, {}, clear=True)
class TerminalPresenceTests(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(processes=None)
        self.ui = SimpleNamespace(_request={"kind": "read"}, _approval=None, _busy=False, _pending_inputs=[])

    @patch("miniagent.lifecycle.foreground_terminal", return_value=True)
    def test_local_wait_starts_only_after_detach(self, foreground):
        policy = TerminalPolicy(self.app, 30, 0, "save")
        for timestamp in (0, 7200):
            self.assertFalse(policy.countdown(self.ui, timestamp))
        foreground.return_value = False
        self.assertFalse(policy.countdown(self.ui, 7201))
        self.assertFalse(policy.countdown(self.ui, 9000))
        self.assertTrue(policy.warning)
        foreground.return_value = True
        self.assertFalse(policy.countdown(self.ui, 9001))
        self.assertFalse(policy.warning)
        foreground.return_value = False
        self.assertFalse(policy.countdown(self.ui, 9500))
        self.assertTrue(policy.countdown(self.ui, 11300))

    @patch("miniagent.lifecycle.foreground_terminal", return_value=True)
    def test_ssh_unknown_cpr_then_loss_and_recovery(self, _):
        os.environ["SSH_TTY"] = "/dev/pts/1"
        policy = TerminalPolicy(self.app, 30, 15, "save")
        beat = policy.heartbeat
        output = Mock(responds_to_cpr=True)
        first = beat.next
        for timestamp in (first, first + 3600):
            beat.tick(output, timestamp)
            self.assertFalse(policy.countdown(self.ui, timestamp))
        beat.acknowledge(timestamp + 1)
        self.assertTrue(policy.connected(timestamp + 31))
        self.assertFalse(policy.connected(timestamp + 47))
        self.assertFalse(policy.countdown(self.ui, timestamp + 47))
        beat.tick(output, timestamp + 1845)
        beat.acknowledge(timestamp + 1846)
        self.assertFalse(policy.countdown(self.ui, timestamp + 1847))
        self.assertIsNone(policy.start)

    def test_hangup_closes_ui_without_waiting_for_timeout(self):
        policy = TerminalPolicy(self.app, 30, 0, "save")
        app = Mock(is_done=False)
        finish = Mock()
        policy._hangup()
        policy.tick(self.ui, app, None, finish)
        app.exit.assert_called_once_with()
        finish.assert_not_called()
        self.assertFalse(policy.expired)

    @unittest.skipUnless(hasattr(os, "tcgetpgrp"), "POSIX job control")
    @patch("sys.stdout")
    @patch("sys.stdin")
    def test_local_foreground_group(self, stdin, stdout):
        with patch("os.tcgetpgrp", side_effect=[os.getpgrp(), os.getpgrp() + 1, OSError()]):
            self.assertTrue(foreground_terminal())
            self.assertFalse(foreground_terminal())
            self.assertTrue(foreground_terminal())
        stdin.isatty.return_value = False
        self.assertFalse(foreground_terminal())
