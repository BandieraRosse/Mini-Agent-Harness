"""Profiling must preserve failures and never retain process arguments."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import profile_tests as profile


class ProfileTests(unittest.TestCase):
    def test_timing_and_process_counts(self):
        result = profile.Timings(io.StringIO(), False, 0)
        with patch.object(profile, "perf_counter", side_effect=[0, 1, 2, 5]):
            for case in (self, ProfileTests("test_history")):
                result.startTest(case)
                result.audit("subprocess.Popen", ("private",))
                result.audit("open", ())
                result.stopTest(case)
        with redirect_stdout(io.StringIO()) as output:
            profile.report(result, 5)
        lines = output.getvalue().splitlines()
        self.assertIn("tests.test_profile_tests.ProfileTests.test_history", lines[2])
        self.assertEqual(lines[-1].split(), ["4.000", "2", __name__])
        self.assertNotIn("private", output.getvalue())

    def test_history(self):
        with tempfile.TemporaryDirectory() as root, redirect_stdout(io.StringIO()) as output:
            path = Path(root) / "profile.json"
            path.write_text("invalid", encoding="utf-8")
            for value in range(6):
                profile.update_history(path, value)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [1, 2, 3, 4, 5])
            self.assertIn("median 3.000s, standard deviation 1.414s", output.getvalue())

    def test_failure_or_empty_run_does_not_update_history(self):
        with patch.object(profile.unittest.defaultTestLoader, "discover") as discover, \
                patch.object(profile.unittest, "TextTestRunner") as runner, \
                patch.object(profile, "update_history") as save, redirect_stdout(io.StringIO()):
            result = runner.return_value.run.return_value
            for success, count in [(False, 1), (True, 0), (True, 1)]:
                result.wasSuccessful.return_value = success
                result.testsRun = count
                self.assertEqual(profile.main(), int(not (success and count)))
            discover.assert_called_with("tests")
            save.assert_called_once()
