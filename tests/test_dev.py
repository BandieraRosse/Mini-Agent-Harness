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

    def test_fast_and_changed_keep_goal_tests_and_skip_browser(self):
        self.existing_env()
        self.assertEqual(dev.main([*self.args, "test-fast"]), 0)
        with patch.object(subprocess, "check_output", return_value=b""), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dev.main([*self.args, "test-changed"]), 0)
        fast, unchanged = self.commands()
        self.assertEqual(fast, unchanged)
        self.assertIn("tests.test_goals", fast)
        self.assertNotIn("tests.browser_checks", fast)
        for name in set(dev.FAST_MODULES).union(*dev.RELATED.values()):
            self.assertTrue((dev.ROOT / "tests" / f"test_{name}.py").is_file(), name)

    def test_changed_combines_tracked_and_new_tests_without_duplicates(self):
        self.existing_env()
        paths = [b"miniagent/events.py\0tests/test_goals.py\0docs/a b.md\0", b"tests/test_api.py\0"]
        with patch.object(subprocess, "check_output", side_effect=paths) as git, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dev.main([*self.args, "test-changed"]), 0)
        self.assertIn("HEAD", git.call_args_list[0].args[0])
        self.assertIn("--others", git.call_args_list[1].args[0])
        self.assertEqual(self.commands(), [[str(self.python), "-m", "unittest", "-q",
                                            "tests.test_api", "tests.test_cli", "tests.test_goals"]])

    def test_changed_falls_back_for_unknown_deleted_or_unavailable_paths(self):
        for name in ("tests/storage_case.py", "tests/test_deleted.py", "miniagent/new.py",
                     "miniagent/prompts/instructions.md", "pyproject.toml"):
            self.assertEqual(dev.select_tests(["tests/test_core.py", name]), dev.TESTS)
        with patch.object(subprocess, "check_output", side_effect=FileNotFoundError):
            self.assertEqual(dev.changed_tests(), dev.TESTS)

    def test_changed_previews_branch_and_worktree_without_running(self):
        self.existing_env()
        paths = [b"abc123\n", b"miniagent/events.py\0", b"tests/test_api.py\0"]
        with patch.object(subprocess, "check_output", side_effect=paths) as git, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(dev.main([*self.args, "test-changed", "--base", "main", "--list"]), 0)
        self.assertEqual(git.call_args_list[0].args[0], ["git", "merge-base", "--", "HEAD", "main"])
        self.assertIn("abc123", git.call_args_list[1].args[0])
        self.assertEqual(output.getvalue().split(), ["test-changed", "tests.test_api",
                                                     "tests.test_cli", "tests.test_goals"])
        self.run.assert_not_called()
        with patch.object(subprocess, "check_output", side_effect=subprocess.CalledProcessError(1, "git")):
            self.assertEqual(dev.changed_tests("missing"), dev.TESTS)

    def test_repeat_stops_on_first_failed_interpreter(self):
        self.existing_env()
        self.run.side_effect = [None, subprocess.CalledProcessError(1, "unittest")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dev.main([*self.args, "test-repeat", "--count", "3", "tests.test_goals"]), 1)
        self.assertEqual(self.commands(), [[str(self.python), "-m", "unittest", "-q", "tests.test_goals"]] * 2)

    def test_repeat_requires_tests_and_positive_count(self):
        self.existing_env()
        for args in ([], ["--count", "0", "tests.test_goals"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                dev.main([*self.args, "test-repeat", *args])
        self.run.assert_not_called()

    def test_missing_env_and_invalid_args_do_not_install(self):
        for args in (["check"], ["install", "--ask"], ["release"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                dev.main([*self.args, *args])
        self.run.assert_not_called()
