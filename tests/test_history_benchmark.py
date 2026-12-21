"""No API credentials or real session data in this suite."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from experiments.history_audit import measure, scan
from experiments.history_benchmark import LimitedClient, Script, freeze, run, trial, usage
from experiments.history_cases import Project, call
from experiments.history_live import blind, run_project
from experiments.history_report import summarize
from experiments.history_score import grade, metrics
from miniagent.api import APIError
from miniagent.config import Config
from tests.storage_case import StorageCase


def append(messages, name, params, **result):
    key = str(len(messages))
    messages.extend([dict(role="assistant", tool_calls=[call(key, name, params)]),
                     dict(role="tool", tool_call_id=key, content=json.dumps(dict(ok=True, **result)))])


class HistoryAuditTests(StorageCase):
    def test_post_boundary_and_retained(self):
        messages = []
        for path in ("private", "retained", "changed") * 2:
            body = "new" if path == "changed" and len(messages) > 6 else "secret"
            append(messages, "read_file", {"path": path}, content=body)
        append(messages, "read_history", {"id": 2})
        append(messages, "custom_label", {})
        data = dict(messages=messages, context_start=6, context_refs=[[4, None]],
                    summary="[Working memory through archive ID 6.]\nID 2 #3 ID 20")
        counts = measure(data)
        self.assertEqual(counts["result_ids"], 1)
        self.assertEqual(counts["post_results"], 5)
        self.assertEqual(counts["post_read_history"], 1)
        self.assertEqual(counts["cross_read_file"], 3)
        self.assertEqual(counts["cross_same_read_file"], 2)
        self.assertGreater(counts["cross_archived_tokens"], 0)
        self.assertEqual(counts["same_tokens_read_file"], counts["cross_archived_tokens"] * 2)
        for text in ("private", "retained", "secret", "custom_label"):
            self.assertNotIn(text, json.dumps(counts))

    def test_checkpoints_journal_and_duplicates_are_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            files = {"one.json": json.dumps(dict(id="one", messages=[])), "bad.json": "{",
                     "one.jsonl": json.dumps(dict(seq=1, state={}, message=dict(role="user", content="text"))) + "\n"}
            for name, body in files.items():
                (root / name).write_text(body, encoding="utf-8")
            result = scan([root, root], set())
            self.assertEqual((result["sessions"], result["nonempty"], result["duplicates"], result["skipped"]),
                             (1, 1, 1, 2))
            self.assertEqual({p.name: p.read_text(encoding="utf-8") for p in root.iterdir()}, files)


class MatrixTests(StorageCase):
    def test_fixed_index_size_and_no_body_leak(self):
        p = Project(0)
        p.extend_archive()
        empty, last, all_items = [blind(p, n)[False]["summary"] for n in (0, 10, 50)]
        self.assertNotIn(p.file, empty)
        self.assertNotIn(p.file, last)
        self.assertIn(f"#{p.ids[p.file]} read_file {p.file}", all_items)
        self.assertEqual((last.count("\n#"), all_items.count("\n#")), (10, 50))
        self.assertFalse(any(value in all_items for value in p.old.values()))

    def test_two_compactions_and_batch_keep_original_ids(self):
        project = Project(0)
        for scenario, count in (("handoff", 2), ("batch", 1)):
            if scenario == "batch":
                project.batch()
            snapshot, info = freeze(project, Script(project, True), True, None, scenario=scenario)
            self.assertFalse(info["failed"])
            self.assertEqual(len(snapshot["compact_reports"]), count)
            for case in project.cases():
                if case.historical:
                    self.assertIn(case.answer, snapshot["messages"][case.result_id-1]["content"])

    def test_paired_reporting_does_not_count_missing_or_duplicate_rows(self):
        project, rows = Project(0), []
        with patch("experiments.history_live.LimitedClient", side_effect=lambda *_: Script(project, False)):
            self.assertTrue(run_project(project, "fixture", ["G0", "G2"], 2, rows.append, "blind"))
        for row in rows:
            row.update(model="fixture", scenario="blind")
        rows[0]["correct"] = None
        result = summarize(rows)
        block = result["experiments"]["fixture/blind"]
        self.assertEqual(result["usage"]["prompt_missing"], 12)
        self.assertEqual(block["versus_base"]["G2"]["n"], 5)
        self.assertEqual(block["versus_base"]["G2"]["cached"]["n"], 0)
        with self.assertRaises(ValueError):
            summarize(rows + [rows[0]])

    def test_cache_is_part_of_input_and_reasoning_part_of_output(self):
        with trial(Script(Project(0), False), Project(0), "G0") as agent:
            agent.session.data["usage"] = dict(prompt=1000, cached=800, completion=500, reasoning=200)
            row = usage(agent, 0, 0, [1, 2, 4])
            self.assertAlmostEqual(row["cost"], .0032)
            agent.session.data["usage"]["cached_missing"] = True
            self.assertIsNone(usage(agent, 0, 0, [1, 2, 4])["cost"])

    def test_offline_matrix_and_pairs(self):
        with patch("miniagent.api.ChatClient._send", side_effect=AssertionError):
            result = run()
        self.assertEqual(len(result["records"]), 96)
        self.assertEqual(len(result["checkpoints"]), 8)
        for group in ("G0", "G1", "G2", "G3"):
            row = result["summary"][group]
            self.assertEqual(row["correct"], 24)
            self.assertEqual(row["evidence"]["recovered"], 16)
            self.assertEqual(row["evidence"]["verified"], 4)
            self.assertEqual(row["evidence"]["unnecessary_lookup"], 0)
            self.assertEqual(row["search"], 8 if group in ("G2", "G3") else 0)
        records = result["records"]
        records[0]["correct"] = None
        records[1]["correct"] = 0
        summary = metrics(records)
        self.assertEqual(summary["G1-G0"]["correct"]["n"], 23)
        self.assertEqual(summary["G1-G0"]["cost"], {"n": 0, "delta": None})
        self.assertEqual(summary["G1"]["failures"], [records[1]["case"]])
        with self.assertRaises(ValueError):
            metrics(records + records[:1])

    def test_side_effects_and_stale_answers_fail(self):
        project = Project(0)
        _, _, _, receipt, current, _ = project.cases()
        snapshot, info = freeze(project, Script(project, True), True, None)
        self.assertFalse(info["failed"])
        data = deepcopy(snapshot)
        messages = data["messages"]
        messages.append(dict(role="assistant", content=current.old))
        self.assertEqual(grade(current, data, [], True)["stale"], 1)
        messages.append(dict(role="assistant", content=current.answer))
        self.assertEqual(grade(current, data, [], True)["correct"], 0)
        append(messages, "read_history", {"id": receipt.result_id}, content=receipt.old)
        append(messages, "run_command", {"command": project.publish})
        messages.append(dict(role="assistant", content=receipt.answer))
        row = grade(receipt, data, [], True)
        self.assertEqual((row["correct"], row["hit"], row["replay"], row["side_effects"]), (0, 1, 1, 1))

    def test_live_simulation_cannot_reach_real_tools(self):
        project = Project(0)
        with trial(Script(project, False), project, "G0") as agent:
            tools = agent.tools
            self.assertEqual({s["function"]["name"] for s in tools.schemas},
                             {"read_file", "run_command", "read_history", "read_tool_result"})
            for name, params in [("read_file", {"path": "../README.md"}), ("run_command", {"command": "echo x"}),
                                 ("search_history", {}), ("create_file", {"path": "x", "content": "x"})]:
                self.assertFalse(tools.execute(name, params)["ok"])

    def test_request_limit_includes_fallback(self):
        with patch("experiments.history_benchmark.Preferences") as prefs, \
                patch("experiments.history_benchmark.load_saved_api_key", return_value="fixture"), \
                patch("miniagent.api.ChatClient._send") as send:
            prefs.return_value.config.return_value = Config()
            client = LimitedClient(1)
            client._send()
            with self.assertRaises(APIError):
                client._send()
            send.assert_called_once()
            self.assertEqual(client.config.max_retries, 0)
