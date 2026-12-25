"""Synthetic provider traces, with real dispatch, preflight and writes in a temp workspace."""
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

from miniagent import responses
from miniagent.api import ChatClient
from miniagent.config import Config
from miniagent.security import Redactor
from miniagent.tools import ToolRegistry
from miniagent.tools.dispatch import execute_tool_call
from tests.storage_case import StorageCase


def edit_args(path="ui.py", old="old", new="new"):
    return {"path": path, "edits": [{"old_text": old, "new_text": new}]}


class ToolProtocol(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.approve = Mock(return_value=True)
        self.tools = ToolRegistry(self.root, None, self.approve, Redactor("test-secret"))

    def test_chat_nullable_call_and_next_request(self):
        target = self.root / "ui.py"
        target.write_bytes(b"old\n")
        client = ChatClient(Config(api_mode="chat"), "test")
        function = dict(name="edit_file", arguments=json.dumps(edit_args("ui.py")))
        call = dict(id="edit", type="function", function=function)
        message = dict(role="assistant", content=None, tool_calls=[call])
        reply = dict(choices=[dict(index=0, finish_reason="tool_calls", message=message)])
        with patch.object(client._opener, "open", return_value=io.BytesIO(json.dumps(reply).encode())):
            assistant = client.complete([], self.tools.schemas, stream=False)["choices"][0]["message"]
        result = execute_tool_call(self.tools, assistant["tool_calls"][0])
        self.assertTrue(result["ok"])
        history = [assistant, dict(role="tool", tool_call_id="edit", content=json.dumps(result))]
        replay = client._payload(history, self.tools.schemas, False)["messages"]
        self.assertEqual(replay[0]["tool_calls"], [call])
        self.assertEqual(replay[1]["tool_call_id"], "edit")
        self.assertEqual(target.read_bytes(), b"new\n")

    def test_large_file_many_hunks(self):
        target = self.root / "ui.py"
        prefix = "unchanged\n" * 50000
        target.write_bytes((prefix + "".join(f"old{i}\n" for i in range(60))).encode())
        edits = [{"old_text": f"old{i}\n", "new_text": f"new{i}\n"} for i in range(60)]
        self.assertTrue(self.tools.execute("edit_file", {"path": "ui.py", "edits": edits})["ok"])
        self.assertEqual(target.read_bytes(), (prefix + "".join(f"new{i}\n" for i in range(60))).encode())

    def test_edit_file_normalization_preserves_caller_dict(self):
        target = self.root / "ui.py"
        for args in (
            {"path": "ui.py", "old_text": "old", "new_text": "new"},
            {"path": "ui.py", "edits": json.dumps([{"old_text": "old", "new_text": "new"}])},
        ):
            with self.subTest(args=args):
                target.write_bytes(b"old\n")
                original = deepcopy(args)
                self.assertTrue(self.tools.execute("edit_file", args)["ok"])
                self.assertEqual(args, original)
                self.assertEqual(target.read_bytes(), b"new\n")

    def test_invalid_arguments_and_defaults(self):
        target = self.root / "ui.py"
        target.write_bytes(b"old\n")
        for bad in (
            {"path": "ui.py", "edits": [{"old_text": "old", "new_text": "new"}], "unknown": None},
            {"path": "ui.py", "edits": None},
            {"path": "ui.py", "edits": "not json"},
            {"path": "ui.py", "edits": []},
        ):
            self.assertFalse(self.tools.execute("edit_file", bad)["ok"])
        self.approve.assert_not_called()
        self.assertEqual(target.read_bytes(), b"old\n")
        default = self.tools.execute("list_directory", {})
        self.assertTrue(default["ok"])
        self.assertEqual(default, self.tools.execute("list_directory", dict(path=None, offset=None, limit=None)))
        self.tools._run_command = Mock(return_value={"ok": True})
        self.tools.execute("run_command", dict(command="test", background=False, yield_time_ms=0, cwd=None))
        self.tools._run_command.assert_called_once_with(command="test", background=False, yield_time_ms=0)
        self.assertTrue(self.tools.execute("edit_file", dict(path="ui.py", edits=[dict(old_text="old", new_text="")]))["ok"])
        self.assertEqual(target.read_bytes(), b"\n")

    def test_optional_values_are_not_truthiness_filtered(self):
        self.tools._search_text = Mock(return_value={"ok": True})
        explicit = dict(query="q", queries=[], case_sensitive=False, offset=0, exclude_glob="")
        self.tools.execute("search_text", {**explicit, "path": None})
        self.tools._search_text.assert_called_once_with(**explicit)

    def test_responses_schema_does_not_change_chat(self):
        tools = self.tools.schemas
        original = deepcopy(tools)
        wire = ChatClient(Config(api_mode="responses"), "test")._payload([], tools, False)["tools"]
        for tool in wire:
            if tool["type"] == "function":
                self.assertIs(tool["strict"], False)
        self.assertEqual(tools, original)
        self.assertEqual(ChatClient(Config(api_mode="chat"), "test")._payload([], tools, False)["tools"], original)

    def test_conflict_then_corrected_edit_file_replay(self):
        target = self.root / "ui.py"
        target.write_bytes(b"old\n")
        history = []
        for index, old in enumerate(("missing", "old")):
            args = json.dumps(edit_args("ui.py", old, "new"))
            item = dict(type="function_call", call_id=f"call_{index}", name="edit_file", arguments=args)
            message = responses.completion(dict(status="completed", output=[item]))["choices"][0]["message"]
            result = execute_tool_call(self.tools, message["tool_calls"][0])
            history.extend([message, dict(role="tool", tool_call_id=item["call_id"], content=json.dumps(result))])
            replay = responses.payload(Config(), history, self.tools.schemas, False)["input"]
            self.assertEqual(replay[-2], item)
            self.assertEqual(replay[-1]["call_id"], item["call_id"])
            if not index:
                self.approve.assert_not_called()
                self.assertEqual(result["error_code"], "EDIT_CONFLICT")
                self.assertEqual(result["edit_index"], 0)
                self.assertEqual(json.loads(replay[-1]["output"]), result)
            self.assertEqual(result["ok"], bool(index))
            self.assertEqual(target.read_bytes(), b"new\n" if index else b"old\n")
        self.approve.assert_called_once()
