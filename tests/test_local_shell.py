import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import commands, local_shell


class ShellTests(unittest.TestCase):
    def setUp(self):
        self.ui = Mock(tty=True, approval="ask", editor=None)
        self.app = SimpleNamespace(ui=self.ui, workspace=Path.cwd())
        foreground = patch.object(local_shell, "foreground_terminal", return_value=True)
        self.foreground = foreground.start()
        self.addCleanup(foreground.stop)

    @patch.object(local_shell, "_run")
    def test_terminal_and_approval_boundaries(self, run):
        with self.assertRaises(ValueError):
            commands.local(self.app, "/shell", "echo ignored")
        self.ui.approval = "read-only"
        with self.assertRaises(ValueError):
            commands.local(self.app, "/shell", "")
        self.ui.approval = "ask"
        self.foreground.return_value = False
        with self.assertRaises(ValueError):
            commands.local(self.app, "/shell", "")
        self.ui.approve.assert_not_called()
        self.foreground.return_value = True
        self.ui.approve.return_value = False
        commands.local(self.app, "/shell", "")
        self.ui.approve.assert_called_once()
        run.assert_not_called()

    @patch.object(local_shell, "_run", return_value=7)
    def test_plain_shell_returns_to_same_workspace(self, run):
        commands.local(self.app, "/shell", "")
        run.assert_called_once_with(local_shell.shell_argv(), self.app.workspace)
        self.assertIn("退出码 7", self.ui.notice.call_args.args[0])

    @patch.object(local_shell, "_run", side_effect=OSError("launch failed"))
    def test_launch_error_reaches_interactive_error_handler(self, run):
        with self.assertRaisesRegex(OSError, "launch failed"):
            commands.local(self.app, "/shell", "")
        self.ui.notice.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX interactive shell")
    def test_termux_shell_path(self):
        path = "/data/data/com.termux/files/usr/bin/zsh"
        with patch.dict(os.environ, SHELL=path), patch("shutil.which", return_value=path):
            self.assertEqual(local_shell.shell_argv(), [path, "-i"])
