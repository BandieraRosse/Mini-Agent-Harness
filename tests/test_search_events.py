import io
import json
import os
import tempfile
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent import responses, usage, chat
from miniagent.api import ChatClient
from miniagent.budget import model_history, request_size
from miniagent.config import Config
from miniagent.native_search import include_sources
from miniagent.reply import ReplyDisplay
from miniagent.security import Redactor
from miniagent.transport import APIError
from miniagent.ui import Terminal
from miniagent.sessions import Session, validate_and_repair
from miniagent.transcript import search_records
from miniagent.presentation import tool_fragments
from tests.storage_case import StorageCase
from tests.test_native_search import CLAUDE_CALL, CLAUDE_MESSAGE, DEEPSEEK_FAILED, SEARCH, sse


def message(*items):
    result = responses.completion({"status": "completed", "output": [*items, CLAUDE_MESSAGE]})
    return result["choices"][0]["message"]


class Events(StorageCase):
    def setUp(self):
        super().setUp()
        self.config = Config(provider="openai", max_retries=0, search_mode="native")
        self.client = ChatClient(self.config, "synthetic-key")
        self.client.notice = Mock()

    def stream(self, events, output):
        final = {"type": "response.completed", "response": {"status": "completed", "output": output}}
        with patch.object(self.client._opener, "open", return_value=sse(*events, final)) as send:
            result = self.client.complete([], SEARCH)
        send.assert_called_once()
        return result["choices"][0]["message"]

    def test_sparse_and_reload(self):
        done = dict(type="response.output_item.done", output_index=0, item=CLAUDE_CALL)
        other = dict(done, output_index=1, item=DEEPSEEK_FAILED)
        sparse = dict(type="web_search_call", id=CLAUDE_CALL["id"])
        read = dict(type="function_call", name="read_file", call_id="r", arguments='{"path":"x"}')
        msg = self.stream([done, done, other, dict(done, item=sparse)], [sparse, CLAUDE_MESSAGE, read])
        self.assertEqual(len(msg["native_search"]["actions"]), 2)
        with tempfile.TemporaryDirectory() as tmp:
            def session():
                return Session(Path(tmp), "openai", "test")
            s = session()
            s.append({"role": "user", "content": "test"})
            s.append(msg)
            s.append(dict(role="tool", tool_call_id="r", content='{"ok":true}', tool_ms=99))
            s.save()
            s.close()
            restored = session()
            restored.load(s.data["id"])
            restored.close()
            for data in (s.data, restored.data):
                rows = usage.summarize(data)
                self.assertEqual(rows["total"]["calls"], 1)
                row = rows["native"]
                for key, count in dict(responses=1, actions=2, search=1, completed=1, failed=1,
                                       sources=2, citations=1, timed=0).items():
                    self.assertEqual(row[key], count, key)
                self.assertIn("客户端观察耗时 未知", "\n".join(usage.report(rows)))

    def test_privacy_states_and_replay(self):
        for value, state in (([], "empty"), (None, "invalid"), (12, "invalid")):
            msg = message(dict(type="web_search_call", action={"sources": value}))
            self.assertEqual(msg["native_search"]["actions"][0]["sources_state"], state)
        sources = [{"url": f"https://u:private@a.org/{i}?key=private"} for i in range(23)]
        action = dict(type="search", queries=["a、b", "token=private\x1b"], sources=sources + sources)
        msg = message(dict(type="web_search_call", action=action))
        self.assertNotIn("private", str(msg))
        event = msg["native_search"]["actions"][0]
        self.assertEqual(event["queries"][0], "a、b")
        self.assertEqual(event["sources_count"], 23)
        self.assertEqual(len(event["sources"]), 20)
        self.assertNotIn("native_search", str(chat.payload(self.config, [msg], [], False)))
        self.assertNotIn("native_search", list(model_history([msg], preview_count=1))[0])
        plain = {k: v for k, v in msg.items() if k not in ("native_search", "search_notes")}
        for chars in (True, False):
            self.assertEqual(request_size([msg], [], self.config, chars=chars),
                             request_size([plain], [], self.config, chars=chars))
        self.assertNotIn("native_search", str(self.client._payload([msg], [], False)))
        self.assertEqual(message()["native_search"]["actions"], [])
        event["queries"] = ["x" * 9000]
        with self.assertRaises(ValueError):
            validate_and_repair([msg])

    def test_timing_and_notices(self):
        notice = dict(type="response.web_search_call.in_progress", item_id=CLAUDE_CALL["id"])
        end = dict(notice, type="response.web_search_call.completed")
        with patch("miniagent.native_search.monotonic", side_effect=[1, 2.25]):
            msg = self.stream([notice, end], [CLAUDE_CALL, CLAUDE_MESSAGE])
        self.assertEqual(msg["native_search"]["actions"][0]["observed_ms"], 1250)
        records = search_records(msg, str, 1)
        self.assertIn("1.25s", "".join(t for _, t in tool_fragments(records[0])))
        msg = self.stream([end], [CLAUDE_MESSAGE])
        self.assertEqual(msg["native_search"]["actions"], [])

    def test_default_and_scope(self):
        with patch.dict(os.environ, MINIAGENT_SEARCH_SOURCES_BASE="0"):
            self.assertEqual(self.client._payload([], SEARCH, True)["include"], ["reasoning.encrypted_content"])
            msg = self.stream([], [dict(type="web_search_call"), CLAUDE_MESSAGE])
            self.assertEqual(msg["native_search"]["source_request"], "disabled")
        self.assertIn("web_search_call.action.sources", self.client._payload([], SEARCH, True)["include"])
        with patch.dict(os.environ, MINIAGENT_SEARCH_SOURCES_BASE=self.config.api_base):
            for stream in (True, False):
                self.assertEqual(
                    self.client._payload([], SEARCH, stream)["include"],
                    ["reasoning.encrypted_content", "web_search_call.action.sources"],
                )
            self.assertEqual(self.client._payload([], [], True).get("include"), ["reasoning.encrypted_content"])
            payload = {"tools": [{"type": "web_search"}], "include": ["other"]}
            for _ in range(2):
                include_sources(payload, self.config.api_base)
            self.assertEqual(payload["include"], ["other", "web_search_call.action.sources"])

    def test_source_fallback(self):
        for status, detail in [(400, "unsupported web_search_call.action.sources"),
                               (400, "Invalid value: 'web_search_call.action.sources'"),
                               (400, "Unsupported parameter: 'include[1]'"),
                               (422, "Unknown parameter: 'include'")]:
            client = ChatClient(self.config, "synthetic-key")
            client.notice = Mock()
            body = io.BytesIO(json.dumps({"error": {"message": detail}}).encode())
            error = urllib.error.HTTPError("https://example.org", status, "rejected", {}, body)
            output = [dict(type="web_search_call"), CLAUDE_MESSAGE]
            final = dict(type="response.completed", response=dict(status="completed", output=output))
            with patch.object(client._opener, "open", side_effect=[error, sse(final), sse(final)]) as send:
                for _ in range(2):
                    msg = client.complete([], SEARCH)["choices"][0]["message"]
                    self.assertEqual(msg["native_search"]["source_request"], "unsupported")
                    self.assertIn("接口不支持", search_records(msg, str, 1)[0].result["native_detail"])
            first, second, third = [json.loads(c.args[0].data) for c in send.call_args_list]
            self.assertEqual(first["include"], ["reasoning.encrypted_content", "web_search_call.action.sources"])
            if detail == "Unknown parameter: 'include'":
                del first["include"]
            else:
                first["include"].remove("web_search_call.action.sources")
            self.assertEqual(first, second)
            self.assertEqual(second, third)
            client.notice.assert_called_once()

    def test_no_reissue(self):
        body = io.BytesIO(b'{"error":{"message":"invalid input; include more context"}}')
        error = urllib.error.HTTPError("https://example.org", 400, "rejected", {}, body)
        with patch.object(self.client._opener, "open", side_effect=error) as send:
            with self.assertRaises(APIError):
                self.client.complete([], SEARCH)
            send.assert_called_once()
        with patch.dict(os.environ, MINIAGENT_SEARCH_SOURCES_BASE=self.config.api_base):
            for status in (403, 401, 429):
                body = io.BytesIO(b'{"error":{"message":"unsupported web_search_call.action.sources"}}')
                error = urllib.error.HTTPError("https://example.org", status, "rejected", {}, body)
                with patch.object(self.client._opener, "open", side_effect=error) as send:
                    with self.assertRaises(APIError):
                        self.client.complete([], SEARCH)
                    send.assert_called_once()
            self.client.config = replace(self.config, max_retries=2)
            stream = sse(dict(type="response.output_item.added", item=CLAUDE_CALL))
            with patch.object(self.client._opener, "open", return_value=stream) as send:
                with self.assertRaises(APIError):
                    self.client.complete([], SEARCH)
                send.assert_called_once()

    def test_cards_and_switches(self):
        output = [dict(type="web_search_call"), DEEPSEEK_FAILED, CLAUDE_CALL]
        msg = message(*output)
        msg["native_search"]["source_request"] = "requested"
        self.assertEqual(self.stream([], [*output, CLAUDE_MESSAGE])["native_search"], msg["native_search"])
        self.assertEqual(usage.summarize({"messages": [msg]})["native"]["requested"], 1)
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        display = ReplyDisplay(ui, self.config, [])
        display.callbacks()
        display.reconcile(msg, True)
        def cards():
            return ["".join(t for _, t in tool_fragments(r)) for r in ui.events if hasattr(r, "result")]
        live = cards()
        self.assertIn("已请求来源，响应未提供", live[0])
        self.assertIn("arxiv.org", live[2])
        ui.restore([msg])
        self.assertEqual(live, cards())
        self.assertEqual(len(live), 4)
        for label, card in zip(("状态未知", "失败", "已完成", "回答引用"), live):
            self.assertIn(label, card)
        with patch.dict(os.environ, MINIAGENT_SEARCH_RECORD="0", MINIAGENT_SEARCH_STATS="0"):
            old = message(CLAUDE_CALL)
            self.assertNotIn("native_search", old)
            rows = usage.summarize({"messages": [old, msg]})
            self.assertEqual(rows["native"]["legacy"], 1)
            self.assertEqual(rows["native"]["actions"], 3)
            self.assertNotIn("厂商搜索", "".join(usage.report(rows)))

    def test_unlinked_and_out_of_order(self):
        no_id = dict(type="response.output_item.done", item=dict(type="web_search_call"))
        msg = self.stream([no_id, no_id], [CLAUDE_MESSAGE])
        self.assertTrue(msg["native_search"]["unlinked"])
        self.assertEqual(msg["native_search"]["actions"], [])
        end = dict(type="response.web_search_call.completed", output_index=0)
        start = dict(end, type="response.web_search_call.in_progress")
        with patch("miniagent.native_search.monotonic", side_effect=[1, 2]):
            msg = self.stream([end, start], [CLAUDE_CALL, CLAUDE_MESSAGE])
        self.assertIsNone(msg["native_search"]["actions"][0]["observed_ms"])
