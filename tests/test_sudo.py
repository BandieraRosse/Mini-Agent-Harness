"""Exercise Linux terminal handoff and grant lifecycle without privilege changes."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from miniagent import commands, sudo
from miniagent.processes import ProcessManager
from miniagent.tools.registry import ToolRegistry
from miniagent.ui import Terminal


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux sudo")
class SudoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        fake = root / "sudo"
        fake.write_text("""#!/bin/sh
read pid name state parent group sid rest < /proc/self/stat
echo "$parent $sid $pid $group" >> "$0.trace"
case "$*" in
    '-n -v') test ! -e "$0.mixed";;
    '-n -k') exit 0;;
    '-n -u root -- /usr/bin/timeout -k 2 2 /bin/sh -c /usr/bin/id -u') cat "$0.mixed";;
    '-S -v') test -t 0 && test -t 2 && printf 'AUTH' >&2 && read answer && test "$answer" = test;;
    '-n -u root -- '*) shift 4; exec "$@";;
    *) exit 9;;
esac
""")
        fake.chmod(0o700)
        self.trace = root / "sudo.trace"
        stub = patch.object(sudo, "SUDO", str(fake))
        stub.start()
        self.addCleanup(stub.stop)
        self.ui = Terminal(str, plain=True)
        self.ui.tty = True
        self.ui.notice = Mock()
        self.manager = ProcessManager(root, self.ui.approve, str)
        self.addCleanup(self.manager.close)
        self.ui.sudo = self.manager.sudo
        self.app = SimpleNamespace(ui=self.ui, processes=self.manager)
        self.tools = ToolRegistry(root, self.manager, self.ui.approve, str)

    def run_root(self):
        return self.tools.execute("run_command", {"command": "printf yes", "sudo": True})

    def authorize(self, argument=""):
        with patch.object(sudo, "_verify", return_value=True):
            commands.local(self.app, "/sudo", argument)

    def test_default_and_revoke(self):
        self.assertEqual(self.run_root()["error_code"], "COMMAND_DENIED")
        self.authorize()
        self.assertEqual(self.ui.sudo.label, "sudo 30:00")
        deadline = self.ui.sudo.deadline
        for _ in range(2):
            self.assertEqual(self.run_root()["output"], "yes")
            self.assertEqual(deadline, self.ui.sudo.deadline)
        commands.local(self.app, "/sudo", "status")
        self.assertIn("sudo", self.ui.notice.call_args.args[0])
        commands.local(self.app, "/sudo", "off")
        self.assertFalse(self.run_root()["ok"])

    def test_once_and_modes(self):
        self.authorize("once")
        self.ui.approval = "ask"
        with patch("builtins.input", return_value="n"):
            self.assertEqual(self.run_root()["error_code"], "APPROVAL_DENIED")
        with patch("builtins.input", return_value="y"):
            self.assertTrue(self.run_root()["ok"])
        self.assertFalse(self.run_root()["ok"])
        self.authorize()
        commands.permissions(self.ui, "read-only")
        self.assertFalse(self.ui.sudo.label)
        with self.assertRaises(ValueError):
            self.authorize()

    def test_expiry_failure_and_close(self):
        self.authorize()
        self.ui.sudo.deadline -= 1801
        self.assertFalse(self.run_root()["ok"])
        self.authorize()
        with patch.object(sudo, "_timestamp", return_value=False):
            self.assertFalse(self.run_root()["ok"])
        self.assertFalse(self.ui.sudo.label)
        self.authorize()
        self.manager.close()
        self.assertFalse(self.ui.sudo.label)

    def test_failed_reuse_does_not_enable(self):
        with patch.object(sudo, "_timestamp", return_value=False) as check:
            with self.assertRaisesRegex(ValueError, "复用"):
                self.authorize()
        self.assertEqual([call.args[0] for call in check.call_args_list], ["-v", "-k"])
        self.assertFalse(self.run_root()["ok"])

    def test_mixed_rules_require_root_identity(self):
        mixed = self.trace.with_suffix(".mixed")
        mixed.write_text("1000\n")
        with self.assertRaisesRegex(ValueError, "身份检查"):
            self.authorize()
        self.assertFalse(self.run_root()["ok"])
        mixed.write_text("0\n")
        self.authorize()
        self.assertEqual(self.run_root()["output"], "yes")
        commands.local(self.app, "/sudo", "off")
        self.assertFalse(self.run_root()["ok"])

    def test_terminal_handoff(self):
        import pty
        import select
        from concurrent.futures import ThreadPoolExecutor
        import termios

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        original = termios.tcgetattr(slave)
        with os.fdopen(os.dup(slave)) as stream, patch.object(sys, "stdin", stream), \
                patch.object(sudo, "foreground_terminal", return_value=True), ThreadPoolExecutor() as pool:
            with sudo.password_terminal() as path:
                self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
                future = pool.submit(sudo.authenticate, path)
                self.assertTrue(select.select([master], [], [], 3)[0])
                self.assertIn(b"AUTH", os.read(master, 100))
                os.write(master, b"test\n")
                self.assertTrue(future.result(3))
                self.assertFalse(select.select([master], [], [], .05)[0])
        self.assertEqual(original, termios.tcgetattr(slave))
        self.authorize()
        self.assertTrue(self.run_root()["ok"])
        self.manager.sudo.revoke()
        records = [list(map(int, line.split())) for line in self.trace.read_text().splitlines()]
        self.assertEqual(len(records), 5)  # auth, check, preflight, launch, revoke
        for parent, sid, _, _ in records:
            self.assertEqual((parent, sid), (os.getpid(), os.getsid(0)))
        self.assertEqual(records[3][2], records[3][3])
