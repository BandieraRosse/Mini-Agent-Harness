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


def update(*paths):
    return "*** Begin Patch\n" + "".join(
        f"*** Update File: {path}\n@@\n-old\n+new\n" for path in paths
    ) + "*** End Patch"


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
        function = dict(name="apply_patch", arguments=json.dumps(dict(patch=update("ui.py"), patch_id=None)))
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
        body = "".join(f"@@\n-old{i}\n+new{i}\n" for i in range(60))
        text = f"*** Begin Patch\n*** Update File: ui.py\n{body}*** End Patch"
        self.assertTrue(self.tools.execute("apply_patch", {"patch": text})["ok"])
        self.assertEqual(target.read_bytes(), (prefix + "".join(f"new{i}\n" for i in range(60))).encode())

    def test_optional_id(self):
        target = self.root / "ui.py"
        for extra in ({}, {"patch_id": ""}, {"patch_id": " \t"}, {"patch_id": None}):
            with self.subTest(extra=extra):
                target.write_bytes(b"old\n")
                args = dict(patch=update("ui.py"), **extra)
                original = args.copy()
                self.assertTrue(self.tools.execute("apply_patch", args)["ok"])
                self.assertEqual(args, original)
                self.assertEqual(target.read_bytes(), b"new\n")
        target.write_bytes(b"old\n")
        self.assertTrue(self.tools._apply_patch(update("ui.py"), " ")["ok"])

    def test_invalid_arguments_and_defaults(self):
        target = self.root / "ui.py"
        target.write_bytes(b"old\n")
        for extra in ({"unknown": None}, {"patch": None}, {"patch_id": False}, {"patch_id": " bad "}):
            self.assertFalse(self.tools.execute("apply_patch", {**dict(patch=update("ui.py")), **extra})["ok"])
        self.approve.assert_not_called()
        self.assertEqual(target.read_bytes(), b"old\n")
        default = self.tools.execute("list_directory", {})
        self.assertTrue(default["ok"])
        self.assertEqual(default, self.tools.execute("list_directory", dict(path=None, offset=None, limit=None)))
        self.tools._run_command = Mock(return_value={"ok": True})
        self.tools.execute("run_command", dict(command="test", background=False, yield_time_ms=0, cwd=None))
        self.tools._run_command.assert_called_once_with(command="test", background=False, yield_time_ms=0)
        self.assertTrue(self.tools.execute("replace_text", dict(path="ui.py", old_text="old", new_text=""))["ok"])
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

    def test_syntax_then_corrected_full_patch(self):
        paths = ("ui.py", "build.sh", "Makefile")
        for path in paths:
            (self.root / path).write_bytes(b"old\n")
        valid = update(*paths)
        history = []
        for index, patch_text in enumerate((valid + " »", valid)):
            args = json.dumps(dict(patch=patch_text, patch_id=""))
            item = dict(type="function_call", call_id=f"call_{index}", name="apply_patch", arguments=args)
            message = responses.completion(dict(status="completed", output=[item]))["choices"][0]["message"]
            result = execute_tool_call(self.tools, message["tool_calls"][0])
            history.extend([message, dict(role="tool", tool_call_id=item["call_id"], content=json.dumps(result))])
            replay = responses.payload(Config(), history, self.tools.schemas, False)["input"]
            self.assertEqual(replay[-2], item)
            self.assertEqual(replay[-1]["call_id"], item["call_id"])
            self.assertEqual(json.loads(replay[-1]["output"]), result)
            if not index:
                self.approve.assert_not_called()
                self.assertEqual(result["error_code"], "PATCH_SYNTAX_ERROR")
                self.assertEqual(result["patch_line"], len(valid.splitlines()))
                self.assertEqual(result["offending_line"], "*** End Patch »")
                self.assertEqual(result["expected"], "*** End Patch")
            self.assertEqual(result["ok"], bool(index))
            for path in paths:
                self.assertEqual((self.root / path).read_bytes(), b"new\n" if index else b"old\n")
        self.approve.assert_called_once()
