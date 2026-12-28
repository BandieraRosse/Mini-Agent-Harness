"""The offline experiment report must not hide failures or publish solution content."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments import verified, verified_report as report


class VerifiedReportTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name) / "experiment"
        self.run.mkdir()
        self.a, self.b = "a__b-12", "c__d-456"
        self.ids = [self.a, self.b]
        self.manifest = dict(commit="a" * 40, model="example", effort="high", api="responses",
                             steps=50, max_tokens=100, timeout=900, instances=self.ids,
                             prompt_sha256="1" * 64, extra="sensitive")
        self.official = dict(submitted_instances=2, submitted_ids=self.ids, error_ids=[],
                             resolved_ids=[self.a], unresolved_ids=[], empty_patch_ids=[self.b])
        self.row = dict(stop="complete", calls={"read_file": 1}, errors={}, truncated={},
                        requests=2, seconds=3.5, prompt=90, cached=75, completion=40,
                        extra="sensitive")
        self.save("manifest", self.manifest)
        self.save("miniagent.verified", self.official)
        self.save("gold.control", dict(total_instances=2, submitted_instances=500, completed_ids=self.ids,
                                       resolved_ids=[self.a], unresolved_ids=[self.b], error_ids=[]))
        self.save(self.a, dict(self.row, instance_id=self.a, patch_bytes=50))
        self.save(self.b, dict(self.row, instance_id=self.b, patch_bytes=0, stop="timeout", completion=None))

    def save(self, name, data):
        verified.save(self.run / f"{name}.json", data)

    def test_empty_patches_count_and_missing_usage_stays_unknown(self):
        data = report.collect(self.run, report.controls([self.run]))
        self.assertNotIn("sensitive", json.dumps(data))
        stats = report.aggregate(data)
        self.assertEqual((stats["n"], stats["resolved"], stats["empty_patch"], stats["timeouts"]), (2, 1, 1, 1))
        self.assertEqual(stats["uncached"], 30)
        self.assertIsNone(stats["completion"])
        subset = report.passing_controls(data)
        self.assertEqual(list(subset["cases"]), [self.a])
        self.assertEqual(len(data["cases"]), 2)
        with self.assertRaises(ValueError):
            report.passing_controls(report.collect(self.run))
        with self.assertRaises(ValueError):
            report.collect(self.run, {self.a: True})
        with self.assertRaises(ValueError):
            report.controls([self.run, self.run])

    def test_pair_reports_instance_swaps_and_rejects_mismatched_settings(self):
        before = report.collect(self.run)
        after = report.collect(self.run)
        after["cases"][self.a]["outcome"] = "unresolved"
        after["cases"][self.b]["outcome"] = "resolved"
        self.assertEqual(report.paired(before, after), {"wins": [self.b], "losses": [self.a], "ties": 0})
        for key in ("api", "steps", "effort", "model", "prompt_sha256", "timeout", "max_tokens"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                report.paired(before, {**after, key: "different"})
        after["cases"][self.a]["outcome"] = "error"
        with self.assertRaisesRegex(ValueError, "evaluator"):
            report.paired(before, after)
        del after["cases"][self.a]
        with self.assertRaisesRegex(ValueError, "identical"):
            report.paired(before, after)

    def test_reports_require_complete_and_consistent_unique_verdicts(self):
        for wrong in ({"submitted_ids": [self.a]}, {"submitted_instances": 1},
                      {"resolved_ids": []}, {"error_ids": [self.a]}, {"unresolved_ids": [self.b]}):
            self.save("miniagent.verified", dict(self.official, **wrong))
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                report.collect(self.run)
        self.save("miniagent.verified", self.official)
        for wrong in ({"patch_bytes": 0}, {"instance_id": self.b}, {"stop": "sensitive data"},
                      {"requests": True}, {"seconds": float("nan")}, {"calls": {"unsafe name": 1}}):
            self.save(self.a, {**self.row, "instance_id": self.a, "patch_bytes": 1, **wrong})
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                report.collect(self.run)

    def test_restart_without_legacy_command_does_not_report_a_check(self):
        self.save("manifest", dict(self.manifest, goal=True, resume_after=3))
        for iid in self.ids:
            self.save(iid, dict(self.row, instance_id=iid, patch_bytes=5 if iid == self.a else 0,
                                restarted=True))
        stats = report.aggregate(report.collect(self.run))
        self.assertEqual(stats["restarted"], 2)
        self.assertNotIn("check_passed", stats)

    def test_restart_check_and_resolution_are_independent(self):
        self.save("manifest", dict(self.manifest, goal=True, resume_after=3, check="git diff --check"))
        for iid in self.ids:
            self.save(iid, dict(self.row, instance_id=iid, patch_bytes=5 if iid == self.a else 0,
                                restarted=True, check_passed=True))
        stats = report.aggregate(report.collect(self.run))
        self.assertEqual((stats["restarted"], stats["check_passed"], stats["resolved"]), (2, 2, 1))

    def test_window_override_and_compaction_counters_do_not_change_older_results(self):
        initial = report.collect(self.run)
        self.assertNotIn("compactions", report.aggregate(initial))
        self.save("manifest", dict(self.manifest, context_tokens=32768))
        for iid in self.ids:
            self.save(iid, dict(self.row, instance_id=iid, patch_bytes=5 if iid == self.a else 0,
                                compactions=2 if iid == self.a else 0, fallbacks=int(iid == self.a)))
        changed = report.collect(self.run)
        stats = report.aggregate(changed)
        self.assertEqual((stats["compactions"], stats["fallbacks"], stats["compacted_cases"]), (2, 1, 1))
        with self.assertRaisesRegex(ValueError, "context_tokens"):
            report.paired(initial, changed)
        self.save(self.a, dict(self.row, instance_id=self.a, patch_bytes=5, compactions=0, fallbacks=1))
        with self.assertRaisesRegex(ValueError, "compaction"):
            report.collect(self.run)
        self.save("manifest", dict(self.manifest, context_tokens=100))
        with self.assertRaisesRegex(ValueError, "context_tokens"):
            report.collect(self.run)

    def test_official_test_reports_export_only_counts_and_preserve_missing_details(self):
        detail = self.run / "logs/run_evaluation/verified/miniagent" / self.a / "report.json"
        detail.parent.mkdir(parents=True)
        group = dict(success=["sensitive test name"], failure=[])
        row = dict(resolved=True, tests_status=dict(FAIL_TO_PASS=group, PASS_TO_PASS=group))
        verified.save(detail, {self.a: row})
        data = report.collect(self.run)
        self.assertNotIn("sensitive", json.dumps(data))
        self.assertNotIn("tests", data["cases"][self.b])
        self.assertEqual(data["cases"][self.a]["tests"]["pass_to_pass_success"], 1)
        self.assertEqual(report.aggregate(data)["test_reports"], 1)
        verified.save(detail, {self.a: dict(row, resolved=False)})
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            report.collect(self.run)

    def test_only_disjoint_batches_with_the_same_settings_can_be_joined(self):
        entire = report.collect(self.run)
        a, b = entire["cases"].items()
        runs = {"one": dict(entire, cases=dict([a])), "two": dict(entire, cases=dict([b]))}
        self.assertEqual(report.group(runs, "one,two")["cases"], entire["cases"])
        with self.assertRaisesRegex(ValueError, "repeated"):
            report.group(runs, "one,one")
        runs["two"]["commit"] = "b" * 40
        with self.assertRaisesRegex(ValueError, "identical"):
            report.group(runs, "one,two")

    def test_review_snapshot_never_stages_the_live_index(self):
        with patch.object(verified, "inside", side_effect=["/tmp/draft", "", "", "preview"]) as run:
            self.assertEqual(verified.prediction("box", "base", temporary=True), "preview")
        for command in run.call_args_list[1:]:
            self.assertEqual(command.args[1:4], ("env", "GIT_INDEX_FILE=/tmp/draft/index", "git"))
        self.assertEqual(run.call_args_list[1].args[-2:], ("read-tree", "base"))
        self.assertEqual(run.call_args_list[2].args[-2:], ("add", "-A"))

    def test_reviewed_and_changed_are_separate_from_resolution(self):
        self.save("manifest", dict(self.manifest, review_sha256="a"*64))
        for iid in self.ids:
            self.save(iid, dict(self.row, instance_id=iid, patch_bytes=5 if iid == self.a else 0,
                                reviewed=True, patch_changed=iid == self.a))
        stats = report.aggregate(report.collect(self.run))
        self.assertEqual((stats["reviewed"], stats["patch_changed"], stats["resolved"]), (2, 1, 1))
        self.save(self.a, dict(self.row, instance_id=self.a, patch_bytes=5, reviewed=False, patch_changed=True))
        with self.assertRaisesRegex(ValueError, "without a review"):
            report.collect(self.run)

    def test_discovery_only_counts_first_replay_and_never_exports_text(self):
        from types import SimpleNamespace
        from experiments.discovery import Discovery
        from miniagent.budget import estimate_tokens
        from tests.test_core import call

        probe = Discovery()
        probe.configure(SimpleNamespace(schemas=[dict(function=dict(name="read_file"))]), [])
        probe.request([])
        args = json.dumps(dict(path="sensitive", limit=1, max_tokens=1500))
        result = dict(ok=True, path="sensitive", content="1: sensitive", truncated=True, cut_reason="tokens")
        raw = dict(role="tool", tool_call_id="r", content=json.dumps(result))
        probe.observe([call("r", args, "read_file")], [raw])
        probe.request([{**raw, "content": "projected sensitive"}])
        probe.request([raw])
        probe.observe([call("t", args, "read_file")], [{**raw, "tool_call_id": "t"}])
        first, pending = probe.events
        self.assertEqual(first["tokens"], estimate_tokens("projected sensitive"))
        self.assertTrue(first["budget"])
        self.assertEqual(first["max_tokens"], 1500)
        self.assertEqual((first["repeat"], pending["repeat"]), (0, 1))
        self.assertNotIn("tokens", pending)
        self.assertNotIn("sensitive", json.dumps(probe.events))

    def test_metrics_count_only_observed_calls_and_do_not_include_command_text(self):
        from tests.test_core import call
        messages = [
            {"role": "assistant", "tool_calls": [
                call("a", '{"command":"pytest sensitive"}', "run_command"), call("b", "{}", "edit_file")]},
            {"role": "tool", "tool_call_id": "a", "content": '{"ok": false, "error_code":"COMMAND_FAILED"}'},
        ]
        result = verified.metrics(messages, [])
        self.assertNotIn("sensitive", json.dumps(result))
        self.assertIsNone(result["prompt"])
        self.assertEqual(result["calls"], {"run_command": 1})
        self.assertEqual(result["errors"], {"run_command/COMMAND_FAILED": 1})
        self.assertEqual(result["first_test_command"], 1)
