"""Regression tests for the isolated unittest scheduler."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import subprocess
import threading
import unittest
from unittest.mock import patch

from scripts import run_tests as runner


class RunnerTests(unittest.TestCase):
    def test_jobs_preserve_selection_and_module_fixtures(self):
        self.assertIn("tests.test_goals", runner.FAST)
        self.assertNotIn("tests.browser_checks", runner.FAST)
        for targets in (runner.FAST, runner.full_targets()):
            self.assertTrue(targets)
            for jobs in (1, 2, 3, 8):
                shards, alone = runner.groups(targets, jobs)
                self.assertLessEqual(len(shards), jobs)
                combined = [*shards, alone]
                self.assertCountEqual([name for group in combined for name in group], targets)
                modules = [set(name.split('.')[1] for name in group) for group in combined]
                self.assertEqual(sum(map(len, modules)), len(set().union(*modules)))
        self.assertCountEqual(alone, runner.EXCLUSIVE)
        self.assertNotIn("tests.browser_checks", targets)
        self.assertEqual(set(targets), {"tests." + p.stem for p in Path("tests").glob("test*.py")})

    def test_concurrent_failures_visible_and_exclusive_runs_last(self):
        barrier = threading.Barrier(2, timeout=5)
        finished = []

        def execute(names):
            name, = names
            if name in runner.EXCLUSIVE:
                self.assertCountEqual(finished, ["tests.a", "tests.b"])
                return subprocess.CompletedProcess(names, 0, b"exclusive\n")
            barrier.wait()
            finished.append(name)
            return subprocess.CompletedProcess(names, 7 if name == "tests.a" else 1, name.encode() + b" failed\n")

        with patch.object(runner, "run_group", side_effect=execute), patch.object(runner.sys, "stdout") as output:
            self.assertEqual(runner.run(["tests.a", "tests.test_reattach", "tests.b"], 2), 7)
        self.assertEqual([c.args[0] for c in output.buffer.write.call_args_list],
                         [b"tests.a failed\n", b"tests.b failed\n", b"exclusive\n"])

    def test_serial_uses_native_discovery_and_preserves_exit(self):
        with patch.object(runner.subprocess, "run") as run:
            run.return_value.returncode = 5
            self.assertEqual(runner.main(["--full", "--jobs", "1"]), 5)
            self.assertEqual(run.call_args.args[0][1:], ["-m", "unittest", "discover", "-s", "tests", "-q"])
            self.assertEqual(runner.main(["--jobs", "1"]), 5)
            self.assertEqual(run.call_args.args[0][1:], ["-m", "unittest", "-q", *runner.FAST])

    def test_invalid_job_count_or_conflicting_selection_fails(self):
        for args in (["--jobs", "0"], ["--jobs", "9"], ["--full", "tests.test_goals"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                runner.main(args)
