"""Controlled retrieval trials. No model, shell, or network calls."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock

from experiments.compact_history import HistoryExperiment
from miniagent.core import Agent
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from tests.storage_case import StorageCase
from tests.test_core import call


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
        self.assertEqual(self.tools.execute("search_history", {})["items"], [])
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
        self.assertIn("search_history", [s["function"]["name"] for s in self.tools.schemas])
        self.tools.profile = {"tools": ["search_history"]}
        self.assertEqual(self.tools.schemas, [])
        self.assertFalse(self.tools.execute("search_history", {})["ok"])
        normal = ToolRegistry(self.root, None, None, str)
        self.assertNotIn("search_history", [s["function"]["name"] for s in normal.schemas])
        self.assertFalse(normal.execute("search_history", {})["ok"])
