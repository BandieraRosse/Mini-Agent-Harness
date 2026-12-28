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
            [str(self.python), "-m", "ruff", "check", "miniagent", "scripts", "tests", "experiments", "agent.py"],
        ])

    def test_fast_defaults_full_opt_in_and_coverage_preserves_discovery(self):
        self.existing_env()
        for task in ("test", "test-fast", "check", "test-full", "check-full"):
            self.run.reset_mock()
            self.assertEqual(dev.main([*self.args, task, "--jobs", "1"]), 0)
            flags = ["--full"] if task.endswith("-full") else []
            self.assertEqual(self.commands()[-1], [str(self.python), "-m", "scripts.run_tests", *flags, "--jobs", "1"])
            self.assertEqual(len(self.commands()), 4 if task.startswith("check") else 1)
            if task.startswith("check"):
                self.assertEqual(self.commands()[2][1:], ["-m", "scripts.audit", "--changed"])
        self.assertEqual(dev.main([*self.args, "coverage"]), 0)
        self.assertEqual(self.commands()[-2:], [
            [str(self.python), "-m", "coverage", "run", "-m", "unittest", "discover", "-s", "tests", "-q"],
            [str(self.python), "-m", "coverage", "report"],
        ])

    def test_audit_commands(self):
        self.existing_env()
        for args in (["audit"], ["audit", "--changed"], ["check-docs"]):
            self.assertEqual(dev.main([*self.args, *args]), 0)
            self.assertEqual(self.commands()[-1][1:], ["-m", "scripts." + args[0].replace("-", "_"), *args[1:]])

    def test_browser_checks_are_opt_in(self):
        self.existing_env()
        self.assertEqual(dev.main([*self.args, "test-browser"]), 0)
        self.assertEqual(self.commands(), [[str(self.python), "-m", "unittest", "tests.browser_checks", "-q"]])

    def test_unchanged_uses_fast_runner_and_mappings_exist(self):
        self.existing_env()
        self.assertEqual(dev.main([*self.args, "test-fast"]), 0)
        with patch.object(subprocess, "check_output", return_value=b""), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dev.main([*self.args, "test-changed"]), 0)
        fast, unchanged = self.commands()
        self.assertEqual(fast, unchanged)
        self.assertEqual(fast, [str(self.python), "-m", "scripts.run_tests"])
        for name in set().union(*dev.RELATED.values()):
            self.assertTrue((dev.ROOT / "tests" / f"test_{name}.py").is_file(), name)

    def test_changed_combines_tracked_and_new_tests_without_duplicates(self):
        self.existing_env()
        paths = [b"miniagent/events.py\0tests/test_goals.py\0docs/a b.md\0", b"tests/test_api.py\0"]
        with patch.object(subprocess, "check_output", side_effect=paths) as git, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dev.main([*self.args, "test-changed"]), 0)
        self.assertIn("HEAD", git.call_args_list[0].args[0])
        self.assertIn("--others", git.call_args_list[1].args[0])
        self.assertEqual(self.commands(), [[str(self.python), "-m", "scripts.run_tests",
                                            "tests.test_api", "tests.test_cli", "tests.test_goals"]])

    def test_version_and_settings_changes_select_related_modules(self):
        suite = dev.select_tests(["pyproject.toml", "miniagent/__init__.py", "CHANGELOG.md"])
        self.assertIn("tests.test_release_build", suite)
        self.assertIn("tests.test_release", suite)
        self.assertIn("tests.test_settings", dev.select_tests(["miniagent/model_menu.py"]))

    def test_changed_falls_back_for_unknown_deleted_or_unavailable_paths(self):
        for name in ("tests/storage_case.py", "tests/test_deleted.py", "miniagent/new.py",
                     "miniagent/prompts/instructions.md"):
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
