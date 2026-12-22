"""CLI contract shared by Make recipes and native Python invocations."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import dev


class DevTasks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.venv = Path(tmp.name) / "env with spaces"
        self.python = self.venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.args = ["--venv", str(self.venv)]
        runner = patch.object(subprocess, "run")
        self.run = runner.start()
        self.addCleanup(runner.stop)

    def existing_env(self):
        self.python.parent.mkdir(parents=True)
        self.python.touch()

    def commands(self):
        return [call.args[0] for call in self.run.call_args_list]

    def test_bootstrap_run_forwarding_and_refresh(self):
        self.venv.mkdir()
        flags = ["--ask", "-C", "a b", "--help"]
        self.assertEqual(dev.main([*self.args, "run", *flags]), 0)
        self.assertEqual(self.commands(), [
            [sys.executable, "-m", "venv", str(self.venv)],
            [str(self.python), "scripts/install_terminal.py"],
            [str(self.python), "-m", "miniagent", *flags],
        ])
        for call in self.run.call_args_list:
            self.assertEqual(call.kwargs, {"cwd": dev.ROOT, "check": True})
        self.existing_env()
        self.run.reset_mock()
        dev.main([*self.args, "run"])
        self.assertEqual(self.commands(), [[str(self.python), "-m", "miniagent"]])
        dev.main([*self.args, "install"])
        self.assertEqual(self.commands()[-1], [str(self.python), "scripts/install_terminal.py"])

    def test_stale_stamp_and_dev_install(self):
        self.existing_env()
        stamp = self.venv / ".installed"
        stamp.touch()
        os.utime(stamp, (1, 1))
        with patch.dict(os.environ, VENV=str(self.venv)):
            dev.main(["dev"])
        self.assertEqual(self.commands(), [
            [str(self.python), "scripts/install_terminal.py"],
            [str(self.python), "-m", "pip", "install", "-e", ".[dev]"],
        ])
        self.assertGreater(stamp.stat().st_mtime, 1)

    def test_failed_install_does_not_mark_ready(self):
        self.existing_env()
        self.run.side_effect = subprocess.CalledProcessError(5, "install")
        self.assertEqual(dev.main([*self.args, "run"]), 5)
        self.assertFalse((self.venv / ".installed").exists())
        self.run.assert_called_once()

    def test_check_stops_on_first_failure(self):
        self.existing_env()
        self.run.side_effect = [None, subprocess.CalledProcessError(7, "ruff")]
        self.assertEqual(dev.main([*self.args, "check"]), 7)
        self.assertEqual(self.commands(), [
            [str(self.python), "scripts/check_complexity.py"],
            [str(self.python), "-m", "ruff", "check", "miniagent", "scripts", "tests", "agent.py"],
        ])

    def test_test_check_and_coverage_share_suite(self):
        self.existing_env()
        for task in ("test", "check", "coverage"):
            self.assertEqual(dev.main([*self.args, task]), 0)
        test = ["-m", "unittest", "discover", "-s", "tests", "-q"]
        self.assertEqual(self.commands()[0], [str(self.python), *test])
        self.assertEqual(self.commands()[3], self.commands()[0])
        self.assertEqual(self.commands()[4], [str(self.python), "-m", "coverage", "run", *test])
        self.assertEqual(self.commands()[5], [str(self.python), "-m", "coverage", "report"])

    def test_browser_checks_are_opt_in(self):
        self.existing_env()
        self.assertEqual(dev.main([*self.args, "test-browser"]), 0)
        self.assertEqual(self.commands(), [[str(self.python), "-m", "unittest", "tests.browser_checks", "-q"]])

    def test_missing_env_and_invalid_args_do_not_install(self):
        for args in (["check"], ["install", "--ask"], ["release"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                dev.main([*self.args, *args])
        self.run.assert_not_called()
