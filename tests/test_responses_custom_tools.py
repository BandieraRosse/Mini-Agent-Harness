"""Responses API JSON tools, undeclared custom rejection and legacy custom_tool_call replay."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

from miniagent.api import ChatClient, APIError
from miniagent.budget import model_history
from miniagent.config import Config
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.capabilities import grammar_status, grammar_tools
from miniagent.cli import parse_options
from miniagent.tool_protocol import CUSTOM_TOOLS, replay_items
from miniagent.tools import ToolRegistry
from miniagent.tools.dispatch import execute_tool_call
from tests.storage_case import StorageCase
from tests.test_protocol_modes import response


class CustomPatch(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = Config(provider="openai", base_url="https://example.org/v1", api_mode="responses", max_retries=0)
        self.client = ChatClient(self.config, "synthetic-key")
        self.tools = ToolRegistry(self.root, None, Mock(return_value=True), Redactor("synthetic-key"))

    def test_responses_declares_json_edit_tools_only(self):
        self.assertEqual(CUSTOM_TOOLS, {})
        self.assertEqual(parse_options(["--grammar", "off"]).grammar_mode, "off")
        for mode in ("auto", "on", "off"):
            cfg = replace(self.config, grammar_mode=mode)
            self.assertFalse(grammar_tools(cfg))
            self.assertIn("JSON", grammar_status(cfg, set()))
        wire = self.client._payload([], self.tools.schemas, False)["tools"]
        names = {tool["name"] for tool in wire if tool["type"] == "function"}
        self.assertIn("write_file", names)
        self.assertIn("edit_file", names)
        self.assertFalse(any(tool["type"] == "custom" for tool in wire))

    def test_undeclared_custom_tool_call_is_rejected(self):
        item = dict(type="custom_tool_call", call_id="cid", name="apply_patch", input="*** Begin Patch\n*** End Patch")
        with patch.object(self.client._opener, "open", return_value=response(item)), self.assertRaises(APIError):
            self.client.complete([], self.tools.schemas, stream=False)
        self.tools.approve.assert_not_called()

    def test_legacy_custom_tool_call_replays_safely_on_resume(self):
        # Archived sessions from earlier versions may contain custom_tool_call items.
        legacy_items = [
            dict(type="custom_tool_call", call_id="c1", name="create_file", input="*** Create File: a.py\nhello\n"),
            dict(type="custom_tool_call", call_id="c2", name="apply_patch", input="*** Begin Patch\n*** End Patch"),
            dict(type="custom_tool_call", call_id="c3", name="repair_patch",
                 input="*** Repair Patch: 0123456789abcdef\n*** Begin Patch\n*** End Patch"),
            dict(type="custom_tool_call", call_id="c4", name="unknown_custom", input="raw"),
        ]
        replayed = list(replay_items(legacy_items, frozenset()))
        self.assertTrue(all(item["type"] == "function_call" for item in replayed))
        self.assertEqual(json.loads(replayed[0]["arguments"]), {"path": "a.py", "content": "hello\n"})
        self.assertEqual(json.loads(replayed[1]["arguments"]), {"patch": "*** Begin Patch\n*** End Patch"})
        self.assertEqual(json.loads(replayed[2]["arguments"])["patch_id"], "0123456789abcdef")
        self.assertEqual(json.loads(replayed[3]["arguments"]), {"input": "raw"})

        # End-to-end session checkpoint restore + payload build + retired call returns UNKNOWN_TOOL.
        session = Session(self.root, "openai", "model")
        self.addCleanup(session.close)
        legacy_call = dict(id="c1", type="function", function=dict(
            name="create_file", arguments=json.dumps({"path": "a.py", "content": "hello\n"})))
        session.append(dict(role="assistant", content=None, tool_calls=[legacy_call],
                            responses_items=[legacy_items[0]]))
        session.append(dict(role="tool", tool_call_id="c1", content=json.dumps({"ok": True, "path": "a.py"})))
        session.close()
        restored = Session(self.root, "openai", "model").load(session.data["id"])
        self.addCleanup(restored.close)
        history = list(model_history(restored.messages, limit=100))
        items = self.client._payload(history, self.tools.schemas, False, self.config)["input"]
        self.assertEqual([i["type"] for i in items], ["function_call", "function_call_output"])
        self.assertEqual(json.loads(items[0]["arguments"]), {"path": "a.py", "content": "hello\n"})
        # If the model tries calling a retired tool after resume, it gets UNKNOWN_TOOL safely.
        self.assertEqual(execute_tool_call(self.tools, legacy_call)["error_code"], "UNKNOWN_TOOL")
