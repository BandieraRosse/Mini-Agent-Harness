"""Controlled retrieval trials. No model, shell, or network calls."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock

from experiments.compact_history import HistoryExperiment
from experiments.history_followup import measure
from miniagent.core import Agent
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from tests.storage_case import StorageCase
from tests.test_core import ScriptedClient, call, completion


class HistoryTrials(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.session = Session(self.root, "deepseek", "test", save=False)
        self.addCleanup(self.session.close)
        self.tools = HistoryExperiment(self.root, None, None, str, lambda: "read-only")
        client = Mock(config=SimpleNamespace(max_tokens=5000))
        self.agent = Agent(client, self.session, self.tools, [], Mock())
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.session.messages.append({"role": "user", "content": "Review the change"})

    def record(self, key, path, body):
        request = call(key, json.dumps({"path": path}), "read_file")
        self.session.messages.extend([
            dict(role="assistant", content=None, tool_calls=[request]),
            dict(role="tool", tool_call_id=key, content=json.dumps(dict(ok=True, content=body))),
        ])

    def compact(self, summary="Review complete"):
        self.session.messages.append(dict(role="assistant", content="Checked"))
        args = json.dumps(dict(summary=summary, keep=[], compress_users=[]))
        self.agent.client.complete.return_value = {"choices": [{"message": {"tool_calls": [
            {"function": {"name": "compact_context", "arguments": args}}]}}]}
        self.assertTrue(self.agent.compact(True))
        self.assertFalse(self.session.data.get("context_failure"))

    def test_missing_reference_and_changed_file(self):
        path = self.root / "orders.py"
        path.write_text("old_rule", encoding="utf-8")
        old = self.tools.execute("read_file", {"path": path.name})
        self.record("first", path.name, old["content"])
        path.write_text("new_rule", encoding="utf-8")
        self.compact()
        self.assertNotIn(path.name, str(self.agent.request_messages()))
        self.assertIn("new_rule", self.tools.execute("read_file", {"path": path.name})["content"])
        match = self.tools.execute("search_history", {"query": "ORDERS", "tool_name": "read_file"})
        self.assertNotIn("old_rule", str(match))
        hit, = match["items"]
        self.assertEqual(hit["id"], 3)
        historical = self.tools.execute("read_history", {"id": hit["id"]})
        self.assertIn("old_rule", historical["content"])

    def test_known_id_needs_no_index(self):
        self.record("first", "orders.py", "old_rule")
        self.compact("Previous result in archive ID 3")
        self.assertIn("archive ID 3", str(self.agent.request_messages()))
        self.assertIn("old_rule", self.tools.execute("read_history", {"id": 3})["content"])

    def test_bounded_pages_and_new_results_excluded(self):
        self.record("one", "a.py", "A")
        self.record("two", "b.py", "B")
        self.assertNotIn("search_history", [s["function"]["name"] for s in self.tools.schemas])
        self.assertFalse(self.tools.execute("search_history", {})["ok"])
        self.compact()
        self.record("three", "c.py", "C")
        page = self.tools.execute("search_history", {"limit": 1})
        self.assertEqual(page["items"][0]["id"], 5)
        more = self.tools.execute("search_history", {"before": page["next_before"]})
        self.assertEqual([r["id"] for r in more["items"]], [3])
        self.assertNotIn("next_before", more)
        for bad in ({"limit": 11}, {"before": 0}, {"other": True}):
            self.assertFalse(self.tools.execute("search_history", bad)["ok"])

    def test_permissions_and_production_isolation(self):
        self.record("one", "private.py", "secret")
        self.compact()
        self.assertIn("search_history", [s["function"]["name"] for s in self.tools.schemas])
        self.tools.profile = {"tools": ["search_history"]}
        self.assertEqual(self.tools.schemas, [])
        self.assertFalse(self.tools.execute("search_history", {})["ok"])
        normal = ToolRegistry(self.root, None, None, str)
        normal.bind_session(self.session)
        self.assertNotIn("search_history", [s["function"]["name"] for s in normal.schemas])
        self.assertFalse(normal.execute("search_history", {})["ok"])
        normal.history_search_enabled = True
        self.assertEqual(normal.execute("search_history", {})["items"][0]["id"], 3)
        normal.profile = {"tools": ["read_history"]}
        self.assertFalse(normal.execute("search_history", {})["ok"])

    def test_reused_call_ids_redaction_and_no_recursive_reads(self):
        self.record("same", "private.py", "A")
        self.record("same", "second.py", "B")
        self.session.messages.extend([
            dict(role="assistant", tool_calls=[call("r", '{"id":3}', "read_history")]),
            dict(role="tool", tool_call_id="r", content='{"ok":true}'),
        ])
        self.session.data["context_start"] = len(self.session.messages)
        self.tools.redact = lambda text: text.replace("private", "[REDACTED]")
        rows = self.tools.execute("search_history", {})["items"]
        self.assertEqual([r["id"] for r in rows], [5, 3])
        self.assertIn("[REDACTED]", rows[1]["preview"])
        self.assertFalse(self.tools.execute("search_history", {"query": "private"})["items"])
        self.assertFalse(self.tools.execute("search_history", {"limit": True})["ok"])

    def test_first_compact_estimate_includes_new_schema(self):
        self.record("one", "orders.py", "old")
        self.compact()
        report = self.session.data["compact_reports"][-1]
        self.assertEqual(report["after"], self.agent.context_usage()[0])

    def test_disk_checkpoint_to_search_and_current_file(self):
        path = self.root / "orders.py"
        path.write_text("RULE = 'original'", encoding="utf-8")
        session = Session(self.root, "deepseek", "fake-model")
        self.addCleanup(session.close)
        ui = Mock(take_pending_inputs=Mock(return_value=[]))
        manager = SimpleNamespace(completion_blockers=lambda: [], cancel_event=None)
        tools = ToolRegistry(self.root, manager, None, str, lambda: "read-only")
        tools.history_search_enabled = True
        read = json.dumps({"path": path.name})
        summary = json.dumps(dict(summary="Checked the project.", keep=[], compress_users=[]))
        client = ScriptedClient([
            completion("", [call("first", read, "read_file")]), completion(),
            completion("", [call("compact", summary, "compact_context")]),
            completion("", [call("find", read.replace('"path"', '"query"'), "search_history")]),
            completion("", [call("then", '{"id":3}', "read_history"), call("now", read, "read_file")]),
            completion(),
        ])
        agent = Agent(client, session, tools, [], ui)
        agent.compaction_budgets = replace(agent.compaction_budgets, recent=0)
        self.assertTrue(agent.run("Review this project"))
        self.assertTrue(agent.compact(True))
        session.close()
        path.write_text("RULE = 'updated'", encoding="utf-8")
        restored = Session(self.root, "deepseek", "fake-model").load("latest")
        self.addCleanup(restored.close)
        agent = Agent(client, restored, tools, [], ui)
        self.assertTrue(agent.run("Compare the old and current rules"))
        self.assertNotIn("original", str(client.requests[3]["messages"]))
        self.assertIn("original", client.requests[-1]["messages"][-2]["content"])
        self.assertIn("updated", client.requests[-1]["messages"][-1]["content"])
        saved = Session(self.root, "deepseek", "fake-model", save=False).load("latest")
        self.addCleanup(saved.close)
        counts = measure(saved.data)
        self.assertEqual(counts["offered_requests"], 3)
        self.assertEqual(counts["changed_page_text"], 1)
        self.assertEqual(counts["converted"], 1)
        self.assertEqual(counts["new_tasks"], 1)
