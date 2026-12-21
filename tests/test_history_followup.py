"""Synthetic checkpoint and journal tests, no external services."""
import json
import tempfile
import unittest
from pathlib import Path

from experiments.history_audit import scan
from experiments.history_cases import call
from experiments.history_followup import measure, report


class FollowupTests(unittest.TestCase):
    def setUp(self):
        self.messages = [{"role": "user", "content": "private"}]
        self.data = dict(id="sample", messages=self.messages, turn_usage={"0": {"requests": 1}},
                         compact_reports=[], context_start=0)

    def append(self, name, args, **result):
        key = str(len(self.messages))
        self.messages += [dict(role="assistant", tool_calls=[call(key, name, args)]),
                          dict(role="tool", tool_call_id=key, content=json.dumps({"ok": True, **result}))]
        return len(self.messages)

    def compact(self):
        self.data["context_start"] = len(self.messages)
        self.data["compact_reports"].append(dict(boundary=len(self.messages), before=3000, after=500, manual=True))

    def new_task(self):
        self.data["turn_usage"][str(len(self.messages))] = dict(requests=3, post_compact_requests=3, history_offered=2)
        self.messages.append(dict(role="user", content="next"))

    def test_multiple_compactions_crossing_and_paging(self):
        args = {"path": "private.txt"}
        cmd = {"command": "private command"}
        self.append("read_file", args, content="secret")
        self.append("run_command", cmd)
        self.compact()
        self.append("read_file", dict(args, offset=1, limit=200), content="secret")
        self.append("read_file", dict(args, offset=2), content="next page")
        self.append("run_command", dict(cmd, timeout=1))
        self.append("run_command", dict(cmd, cwd="other"))
        self.append("run_command", cmd, ok=False)
        self.compact()
        self.new_task()
        self.append("read_file", args, content="new")
        self.append("read_file", args, content="new")
        self.append("run_command", cmd)
        counts = measure(self.data)
        for field, expected in dict(compactions=2, before_tokens=6000, after_tokens=1000, manual=2,
                                    reads=4, same_path=4, repeat_page=3, changed_page_text=1,
                                    same_page_text=2, cross_page=2, cross_same_text=1,
                                    commands=3, repeat_command=2, cross_command=2, post_tasks=2,
                                    new_tasks=1, offered_tasks=1, offered_requests=2).items():
            self.assertEqual(counts[field], expected, field)
        self.assertEqual(report(counts)["repeat_page_rate"], 0.75)
        for text in ("private", "secret", "next page"):
            self.assertNotIn(text, json.dumps(report(counts)))

    def test_search_followed_by_matching_reads_once_per_hit_within_task(self):
        target = self.append("read_file", {"path": "private"}, content="sensitive")
        self.compact()
        self.new_task()
        self.append("search_history", {}, ok=False)
        self.append("search_history", {}, items=[])
        self.append("search_history", {}, items=[{"id": target}])
        self.append("read_history", {"id": target}, ok=False)
        self.append("read_tool_result", {"tool_call_id": "1"}, content="sensitive")
        self.append("read_history", {"id": target}, content="sensitive")
        self.append("search_history", {}, items=[{"id": target}])
        self.new_task()
        self.append("read_history", {"id": target})
        counts = measure(self.data)
        self.assertEqual(counts["converted"], 1)
        self.assertEqual(counts["search_history"], 4)
        self.assertEqual(counts["read_history"], 3)
        self.assertEqual(counts["read_tool_result"], 1)
        self.assertEqual(counts["successful_reads"], 3)
        self.assertEqual(counts["read_tasks"], 2)
        self.assertGreater(counts["lookup_tokens"], 0)
        self.assertEqual(report(counts)["hit_rate"], 0.6667)
        self.assertEqual(report(counts)["read_after_hit_rate"], 0.5)

    def test_same_batch_is_not_a_conversion(self):
        self.compact()
        self.messages.extend([
            dict(role="assistant", tool_calls=[call("a", "search_history", {}), call("b", "read_history", {"id": 1})]),
            dict(role="tool", tool_call_id="a", content='{"ok":true,"items":[{"id":1}]}'),
            dict(role="tool", tool_call_id="b", content='{"ok":true}'),
        ])
        self.assertEqual(measure(self.data)["converted"], 0)

    def test_no_denominator_or_missing_turns_stays_unknown(self):
        self.assertIsNone(report(measure(self.data))["hit_rate"])
        self.data.update(context_start=1, turn_usage={})
        self.append("search_history", {}, items=[{"id": 1}])
        counts = measure(self.data)
        self.assertEqual(counts["unreported_boundaries"], 1)
        self.assertEqual(counts["compactions"], 0)
        self.assertEqual(counts["post_tasks"], 0)
        self.assertIsNone(report(counts)["read_after_hit_rate"])

    def test_invalid_report_does_not_leak_data_or_abort_scan(self):
        self.compact()
        self.data["compact_reports"][0]["before"] = "private"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sample.json"
            path.write_text(json.dumps(self.data), encoding="utf-8")
            counts = scan([path.parent], set(), measure)
            self.assertEqual(dict(counts), {"skipped": 1})
