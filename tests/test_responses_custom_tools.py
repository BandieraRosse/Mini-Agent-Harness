"""Custom patch grammar, SSE, durable replay and protocol fallback."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from unittest import skipUnless
from unittest.mock import Mock, patch

from miniagent.api import ChatClient, APIError
from miniagent.budget import model_history
from miniagent.config import Config
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.tool_protocol import patch_grammar
from miniagent.tools import ToolRegistry
from miniagent.tools.context_patch import parse_context
from miniagent.tools.dispatch import execute_tool_call
from tests.storage_case import StorageCase
from tests.test_protocol_modes import rejected, response, stream
from tests.test_tool_protocol import update

try:
    import lark
except ImportError:
    lark = None

TEXT = update("a", "b").replace("+new", r'+echo "a\b"')
CALL = dict(type="custom_tool_call", call_id="cid", name="apply_patch", input=TEXT)
EVENTS = [
    dict(type="response.output_item.added", output_index=0, item={**CALL, "input": ""}),
    *(dict(type="response.custom_tool_call_input.delta", output_index=0, delta=s) for s in (TEXT[:50], TEXT[50:])),
    dict(type="response.custom_tool_call_input.done", output_index=0, input=TEXT),
    dict(type="response.completed", response=dict(status="completed", output=[CALL])),
]


class CustomPatch(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = Config(provider="openai", base_url="https://example.org/v1", api_mode="responses", max_retries=0)
        self.client = ChatClient(self.config, "synthetic-key")
        self.tools = ToolRegistry(self.root, None, Mock(return_value=True), Redactor("synthetic-key"))
        env = patch.dict(os.environ, MINIAGENT_PATCH_GRAMMAR_BASE=self.config.api_base)
        env.start()
        self.addCleanup(env.stop)

    @skipUnless(lark, "Optional grammar validation requires lark")
    def test_grammar(self):
        parser = lark.Lark(patch_grammar(), parser="lalr")
        for text in (TEXT, TEXT.replace("@@", "@@ anchor").replace("+echo", " context\n+echo"),
                     TEXT.replace("*** End Patch", "*** End of File\n*** End Patch\n"),
                     update("x").replace("-old", "+before\n-old\n@@\n other")):
            parser.parse(text)
            parse_context(text)
        for text in (TEXT + " »", TEXT + "\nmore", "*** Begin Patch\n*** End Patch",
                     TEXT.replace("-old", "old"), TEXT.replace("@@", "*** End of File"),
                     *(TEXT.replace("Update File", kind + " File") for kind in ("Add", "Delete", "Move"))):
            with self.assertRaises(lark.exceptions.UnexpectedInput):
                parser.parse(text)

    def test_stream_write_once_restore_and_switch(self):
        for path in ("a", "b"):
            (self.root / path).write_bytes(b"old\n")
        previews = []
        with patch.object(self.client._opener, "open", return_value=stream(*EVENTS, EVENTS[-1])) as send:
            reply = self.client.complete([], self.tools.schemas, on_tool=previews.append)
        request = json.loads(send.call_args.args[0].data)
        spec = next(t for t in request["tools"] if t.get("name") == "apply_patch")
        self.assertEqual(spec["type"], "custom")
        self.assertEqual(spec["format"]["definition"], patch_grammar())
        self.assertEqual(json.loads(previews[-1]["arguments"]), {"patch": TEXT})
        message = reply["choices"][0]["message"]
        call, = message["tool_calls"]
        result = execute_tool_call(self.tools, call)
        self.assertTrue(result["ok"])
        session = Session(self.root, "openai", "model")
        self.addCleanup(session.close)
        session.append(message)
        session.append(dict(role="tool", tool_call_id="cid", content=json.dumps(result)))
        session.close()
        restored = Session(self.root, "openai", "model").load(session.data["id"])
        self.addCleanup(restored.close)
        history = list(model_history(restored.messages, limit=100))
        items = self.client._payload(history, self.tools.schemas, False)["input"]
        self.assertEqual(items[0], CALL)
        self.assertEqual(items[1]["type"], "custom_tool_call_output")
        self.assertEqual(items[1]["call_id"], "cid")
        other = replace(self.config, base_url="https://other.example.org")
        items = self.client._payload(history, self.tools.schemas, False, other)["input"]
        self.assertEqual([i["type"] for i in items], ["function_call", "function_call_output"])
        chat = self.client._payload(history, self.tools.schemas, False, replace(other, api_mode="chat"))
        self.assertEqual(chat["messages"][0]["tool_calls"], [call])
        self.assertNotIn("responses_items", chat["messages"][0])
        self.tools.approve.assert_called_once()

    def test_incomplete_duplicate_and_undeclared(self):
        for data in (stream(*EVENTS[:-1]), stream(dict(type="response.completed",
                            response=dict(status="completed", output=[CALL, CALL])))):
            with patch.object(self.client._opener, "open", return_value=data), self.assertRaises(APIError):
                self.client.complete([], self.tools.schemas)
        with patch.object(self.client._opener, "open", return_value=response(CALL)), self.assertRaises(APIError):
            self.client.complete([], [], stream=False)
        self.tools.approve.assert_not_called()

    def test_rejected_grammar_rebuilds_paired_history(self):
        with patch.object(self.client._opener, "open", side_effect=[
                response(CALL), rejected("unsupported custom grammar"), response()]) as send:
            answer = self.client.complete([], self.tools.schemas, stream=False)
            history = [answer["choices"][0]["message"], dict(role="tool", tool_call_id="cid", content="{}")]
            self.client.complete(history, self.tools.schemas, stream=False)
        request = json.loads(send.call_args.args[0].data)
        self.assertEqual([i["type"] for i in request["input"]], ["function_call", "function_call_output"])
        self.assertFalse(any(t["type"] == "custom" for t in request["tools"]))
