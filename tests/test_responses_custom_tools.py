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
from miniagent.capabilities import grammar_status, grammar_tools
from miniagent.cli import parse_options
from miniagent.tool_protocol import CUSTOM_TOOLS, patch_grammar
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

    def test_patch_guidance_in_both_formats(self):
        for grammar in (False, True):
            wire = self.client._payload([], self.tools.schemas, False)["tools"] if grammar else self.tools.schemas
            specs = [tool.get("function", tool) for tool in wire]
            spec = next(s for s in specs if s.get("name") == "apply_patch")
            self.assertEqual(spec.get("type") == "custom", grammar)
            self.assertIn("\\ No newline at end of file", spec["description"])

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
        self.assertFalse(grammar_tools(self.client.config))
        self.assertIn("已回退", grammar_status(self.client.config, self.client.disabled))

    def test_route_and_mode_selection(self):
        self.assertEqual(parse_options(["--grammar", "off"]).grammar_mode, "off")
        self.assertEqual(grammar_tools(self.config), {"apply_patch"})
        self.assertFalse(grammar_tools(replace(self.config, grammar_mode="off")))
        forced = replace(self.config, grammar_mode="on")
        self.assertEqual(grammar_tools(forced), CUSTOM_TOOLS.keys())
        self.assertFalse(grammar_tools(replace(forced, api_mode="chat")))
        os.environ.pop("MINIAGENT_PATCH_GRAMMAR_BASE")
        verified = Config(provider="openai", model="gpt-6.3-astra")
        self.assertEqual(grammar_tools(verified), CUSTOM_TOOLS.keys())
        self.assertFalse(grammar_tools(replace(verified, model="unverified")))
        self.assertFalse(grammar_tools(replace(verified, base_url=self.config.api_base, api_mode="responses")))
        self.assertIn("JSON", grammar_status(verified, {"grammar"}))

    @skipUnless(lark, "Optional grammar validation requires lark")
    def test_header_grammars(self):
        raw = '*** Begin Patch\n*** Update File: a\n@@\n-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n*** End Patch'
        lark.Lark(patch_grammar(), parser='lalr').parse(raw)
        lark.Lark(CUSTOM_TOOLS['repair_patch'][0](), parser='lalr').parse('*** Repair Patch: 0123456789abcdef\n' + raw)
        self.assertTrue(all(not lf for _, _, lf in parse_context(raw)['a'][0].body))
        create = lark.Lark(CUSTOM_TOOLS["create_file"][0](), parser="lalr")
        for content in ("", "\n", "  中文\r\n*** End Patch", "\tno newline"):
            create.parse("*** Create File: a b.txt\n" + content)
        repair = lark.Lark(CUSTOM_TOOLS["repair_patch"][0](), parser="lalr")
        repair.parse("*** Repair Patch: 0123456789abcdef\n" + TEXT)
        for parser, raw in ((create, "*** Create File:  \nbody"), (repair, "*** Repair Patch: bad\n" + TEXT)):
            with self.assertRaises(lark.exceptions.UnexpectedInput):
                parser.parse(raw)

    def test_streamed_create_preserves_body_and_approval(self):
        self.client.config = replace(self.config, grammar_mode="on")
        content = '  中文\r\n*** End Patch\n"\\"\t'
        raw = "*** Create File: a b.txt\r\n" + content
        item = {**CALL, "name": "create_file", "input": raw}
        events = [dict(type="response.output_item.added", output_index=0, item={**item, "input": ""}),
                  *(dict(type="response.custom_tool_call_input.delta", output_index=0, delta=s)
                    for s in (raw[:7], raw[7:25], raw[25:])),
                  dict(type="response.completed", response=dict(status="completed", output=[item]))]
        previews = []
        with patch.object(self.client._opener, "open", return_value=stream(*events)):
            reply = self.client.complete([], self.tools.schemas, on_tool=previews.append)
        self.tools.approve.assert_not_called()
        call, = reply["choices"][0]["message"]["tool_calls"]
        self.assertEqual(json.loads(previews[-1]["arguments"]), {"path": "a b.txt", "content": content})
        self.tools.approve.return_value = False
        self.assertEqual(execute_tool_call(self.tools, call)["error_code"], "APPROVAL_DENIED")
        target = self.root / "a b.txt"
        self.assertFalse(target.exists())
        self.tools.approve.return_value = True
        self.assertTrue(execute_tool_call(self.tools, call)["ok"])
        self.assertEqual(target.read_bytes(), content.encode())
        self.assertEqual(execute_tool_call(self.tools, call)["error_code"], "FILE_EXISTS")

    def test_repair_and_mixed_replay(self):
        self.client.config = replace(self.config, grammar_mode="on")
        history = []

        def invoke(name, raw):
            item = dict(type="custom_tool_call", name=name, input=raw, call_id=name)
            with patch.object(self.client._opener, "open", return_value=response(item)):
                reply = self.client.complete(history, self.tools.schemas, stream=False)
            message = reply["choices"][0]["message"]
            result = execute_tool_call(self.tools, message["tool_calls"][0])
            history.extend([message, dict(role="tool", tool_call_id=name, content=json.dumps(result))])
            return result

        self.assertTrue(invoke("create_file", "*** Create File: a\nreal\n")["ok"])
        mismatch = invoke("apply_patch", update("a"))
        raw = f"*** Repair Patch: {mismatch['patch_id']}\n" + update("a").replace("-old", "-real")
        self.assertTrue(invoke("repair_patch", raw)["ok"])
        self.assertEqual((self.root / "a").read_bytes(), b"new\n")
        items = self.client._payload(history, self.tools.schemas, False, self.config)["input"]
        for index, kind in enumerate(("function_call", "custom_tool_call", "function_call")):
            call, result = items[index * 2:index * 2 + 2]
            self.assertEqual((call["type"], result["type"]), (kind, kind + "_output"))
            self.assertEqual(call["call_id"], result["call_id"])
        self.assertEqual(json.loads(items[4]["arguments"])["patch_id"], mismatch["patch_id"])
        self.assertEqual(json.loads(items[0]["arguments"])["content"], "real\n")
        self.assertEqual(self.tools.approve.call_count, 2)

    def test_reject_invalid_headers_and_other_custom_name(self):
        for mode, name, raw in (("auto", "create_file", "*** Create File: a\n"),  # legacy declares only apply_patch
                                ("on", "create_file", "missing header"), ("on", "create_file", "*** Create File: \nbody"),
                                ("on", "repair_patch", "*** Repair Patch: wrong\n" + TEXT),
                                ("on", "run_command", "echo bad")):
            self.client.config = replace(self.config, grammar_mode=mode)
            data = response({**CALL, "name": name, "input": raw})
            with patch.object(self.client._opener, "open", return_value=data), self.assertRaises(APIError):
                self.client.complete([], self.tools.schemas, stream=False)
        self.tools.approve.assert_not_called()
