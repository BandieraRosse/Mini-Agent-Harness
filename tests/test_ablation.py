"""Experiment measurements stay outside the model context and exported case data."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from experiments import ablation, ablation_report as report
from miniagent.tools.registry import SCHEMAS


class ProbeTests(unittest.TestCase):
    def probe(self, group="B"):
        tools = SimpleNamespace(schemas=SCHEMAS, tool_schemas=SCHEMAS, process_manager=SimpleNamespace(run=Mock()))
        fixed = [{"role": "system", "content": "Prefer dedicated tools. Keep the rest."}]
        probe = ablation.Probe(group)
        probe.configure(tools, fixed)
        return probe, tools, fixed

    def test_interventions_do_not_mutate_shared_schemas_or_change_permissions(self):
        original = copy.deepcopy(SCHEMAS)
        for group in "ABCDEFG":
            _, tools, fixed = self.probe(group)
            self.assertEqual(tools.tool_schemas == original, group != "C")
            self.assertEqual(fixed[0]["content"].startswith("Prefer dedicated tools."), group in "ABCD")
            self.assertTrue(fixed[0]["content"].endswith(" Keep the rest."))
            self.assertEqual([s["function"]["name"] for s in original],
                             [s["function"]["name"] for s in tools.tool_schemas])
        self.assertEqual(SCHEMAS, original)

    def test_only_background_tasks_get_bounded_grace_in_d(self):
        for group in ("B", "D"):
            run = Mock()
            tools = SimpleNamespace(schemas=SCHEMAS, process_manager=SimpleNamespace(run=run))
            ablation.Probe(group).configure(tools, [])
            for options in ({}, {"background": True, "purpose": "service"}, {"background": True}):
                tools.process_manager.run(**options)
                if group == "D" and options == {"background": True}:
                    run.assert_called_with(background=False, yield_time_ms=2000)
                else:
                    run.assert_called_with(**options)

    def test_prefix_repeat_projection_and_private_content(self):
        probe, _, messages = self.probe()
        messages.append({"role": "user", "content": "private"})
        probe.request(messages)
        inputs = [("read_file", {"path": "private"}, {"path": "private", "content": "2: private"}),
                  ("run_command", {"command": "sed -n '2,3p' private"},
                   {"exit_code": 0, "output": "private\nnew\n"}),
                  ("poll_command", {"job_id": "private"}, {"complete": False, "output": ""})]
        calls, results = [], []
        for i, (tool, args, result) in enumerate(inputs):
            calls.append(dict(id=str(i), function=dict(name=tool, arguments=json.dumps(args))))
            results.append(dict(role="tool", tool_call_id=str(i), content=json.dumps(dict(ok=True, **result))))
        original = copy.deepcopy((calls, results, messages))
        probe.observe(calls, results[::-1])
        self.assertEqual((calls, results, messages), original)
        probe.request(messages + [dict(r, content="short") for r in results])
        probe.request(messages)
        self.assertEqual([r["removed"] for r in probe.rows], [0, 0, 3])
        read, shell, poll = probe.rows[0]["tools"]
        self.assertEqual((read["lines"], read["projected"]), (1, 5))
        self.assertEqual((shell["programs"], shell["lines"], shell["repeated"]), (["sed"], 2, 1))
        self.assertTrue(poll["empty"])
        self.assertNotIn("private", json.dumps(probe.rows))

    @unittest.skipUnless(shutil.which("git"), "Git required for experimental snapshots")
    def test_snapshot_includes_untracked_files_without_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root)

            git("init", "-q")
            git("config", "core.autocrlf", "false")
            git("-c", "user.email=test@example.invalid", "-c", "user.name=test", "commit", "--allow-empty", "-qm", "base")
            shots = ablation.Snapshots(root)
            self.assertEqual(shots(1), 0)
            (root / "file").write_bytes(b"private\n")
            status = git("status", "--porcelain")
            self.assertEqual((shots(2), shots(3)), (1, 1))
            self.assertIn(b"private", shots.patches[0])
            self.assertEqual(git("status", "--porcelain"), status)

    def test_retry_is_not_a_decision_and_missing_usage_is_not_zero(self):
        trace = [dict(tools=[], removed=0), dict(tools=[], removed=1)]
        meter = [dict(http=200, input=200, cached=0, output=3, calls={}), dict(http=None),
                 dict(http=200, input=300, cached=50, output=4, calls={})]
        totals = report._traffic(meter, trace)
        self.assertEqual((totals["rounds"], totals["retries"], totals["uncached"]), (2, 1, 450))
        self.assertEqual(totals["broken_gap"], 150)
        meter[-1]["cached"] = None
        with self.assertRaises(ValueError):
            report._traffic(meter, trace)

    def test_passing_snapshot_does_not_imply_final_success(self):
        trace = [dict(tools=[], patch=i) for i in (0, 1, 2)]
        stats = report._progress(trace, [False, True, False], 2)
        self.assertEqual((stats["first_pass"], stats["after_pass"], stats["resolved"]), (2, 1, 0))
        with self.assertRaises(ValueError):
            report._progress(trace, [False, True], 2)

    def test_complete_matrix_required(self):
        rows = [dict(group=g, iid="one", model="test") for g in "ABCDEFG"]
        report.validate(rows)
        for invalid in (rows[:-1], rows + rows[:1], []):
            with self.assertRaises(ValueError):
                report.validate(invalid)
