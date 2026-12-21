"""Server-side search metadata for OpenAI, Gemini, Claude gateways and DeepSeek."""
import io
import json
import unittest
from unittest.mock import Mock, patch

from miniagent.api import ChatClient
from miniagent.config import Config
from miniagent.presentation import ToolRecord, search_note_record, tool_fragments
from miniagent.responses import extract_web_search, search_notes
from miniagent.security import Redactor
from miniagent.tools.registry import SCHEMAS
from miniagent.transcript import TextRecord
from miniagent.ui import Terminal
from miniagent.web import BrowserUI


SEARCH = [t for t in SCHEMAS if t["function"]["name"] == "web_search"]

# Shapes captured from the 8443 gateway (Claude) and api.deepseek.com/responses.
CLAUDE_CALL = {
    "id": "ws_srvtoolu_1", "type": "web_search_call", "status": "completed",
    "action": {"type": "search", "query": "coding agent harness definition"},
    "results": [
        {"type": "web_search_result", "title": "Components of A Coding Agent",
         "url": "https://magazine.sebastianraschka.com/p/components-of-a-coding-agent", "page_age": "13 days ago"},
        {"type": "web_search_result", "title": "HarnessTax", "url": "https://arxiv.org/pdf/2612.05657"},
    ],
}
CLAUDE_MESSAGE = {
    "id": "msg_1", "type": "message", "status": "completed", "role": "assistant",
    "content": [{"type": "output_text", "text": "A harness is the runtime.", "logprobs": [], "annotations": [
        {"type": "web_search_result_location", "title": "HarnessTax", "url": "https://arxiv.org/pdf/2612.05657",
         "cited_text": "...", "encrypted_index": "x"}]}],
}
DEEPSEEK_SEARCH = {
    "type": "web_search_call", "id": "srvtoolu_ds_00", "status": "completed", "kind": "deep_search",
    "action": {"type": "search", "queries": ["what is a coding agent harness", "agent harness definition"],
               "sources": [{"type": "url", "url": "https://pypi.org/project/devharness/", "title": "devharness",
                            "snippet": "wraps it", "site_name": "PyPI"}]},
}
DEEPSEEK_PAGE = {
    "type": "web_search_call", "id": "srvtoolu_ds_01", "status": "completed", "kind": "deep_search",
    "action": {"type": "open_page", "url": "https://ar5iv.labs.arxiv.org/html/2605.18747"},
    "page": {"url": "https://ar5iv.labs.arxiv.org/html/2605.18747", "title": "Code as Agent Harness"},
}
DEEPSEEK_FAILED = {
    "type": "web_search_call", "id": "srvtoolu_ds_02", "status": "failed", "kind": "deep_search",
    "action": {"type": "open_page", "url": "https://example.org/x"}, "error": {"code": "unavailable"},
}
DEEPSEEK_MESSAGE = {
    "type": "message", "status": "completed", "role": "assistant", "phase": "final_answer",
    "content": [{"type": "output_text", "text": "A harness wraps an LLM.", "annotations": [
        {"type": "url_citation", "url": "https://ar5iv.labs.arxiv.org/html/2605.18747",
         "title": "Code as Agent Harness", "start_index": 0, "end_index": 5}]}],
}


def sse(*events):
    return io.BytesIO("".join(f"data: {json.dumps(e)}\n\n" for e in events).encode())


def completed(*items):
    events = [{"type": "response.output_item.added", "output_index": i, "item": dict(item, status="in_progress")}
              for i, item in enumerate(items) if item["type"] == "web_search_call"]
    return sse(*events, {"type": "response.completed", "response": {"status": "completed", "output": list(items)}})


class NativeSearchSources(unittest.TestCase):
    def test_claude_gateway_results_and_location_citations(self):
        notes = search_notes([CLAUDE_CALL, CLAUDE_MESSAGE])
        self.assertEqual(notes[0], "模型调用了厂商自带搜索 · coding agent harness definition")
        # The cited source comes first and is not repeated.
        self.assertEqual(notes[1:], ["来源 · HarnessTax https://arxiv.org/pdf/2612.05657",
                                     "来源 · Components of A Coding Agent "
                                     "https://magazine.sebastianraschka.com/p/components-of-a-coding-agent"])

    def test_deepseek_queries_sources_pages_and_failed_steps(self):
        found = extract_web_search([DEEPSEEK_SEARCH, DEEPSEEK_PAGE, DEEPSEEK_FAILED, DEEPSEEK_MESSAGE])
        self.assertTrue(found["searched"])
        self.assertEqual(found["queries"], DEEPSEEK_SEARCH["action"]["queries"])
        self.assertEqual([s["url"] for s in found["sources"]],
                         ["https://ar5iv.labs.arxiv.org/html/2605.18747", "https://pypi.org/project/devharness/"])

    def test_openai_and_gemini_action_sources_still_work(self):
        call = {"type": "web_search_call", "status": "completed",
                "action": {"query": "python", "sources": [{"type": "url", "url": "https://python.org"}]}}
        self.assertEqual(search_notes([call]), ["模型调用了厂商自带搜索 · python", "来源 · https://python.org"])

    def test_sources_are_capped_and_unsafe_urls_dropped(self):
        results = [{"url": f"https://e.org/{i}", "title": "t"} for i in range(30)]
        results.append({"url": "javascript:alert(1)"})
        notes = search_notes([dict(CLAUDE_CALL, results=results)])
        self.assertEqual(len(notes), 21)
        self.assertFalse(any("javascript" in n for n in notes))


class NativeSearchRequests(unittest.TestCase):
    def test_deepseek_official_declares_its_server_tool(self):
        config = Config(provider="deepseek", api_mode="responses", max_retries=0)
        self.assertTrue(config.native_search)
        client = ChatClient(config, "synthetic-key")
        tools = client._payload([], SEARCH, True)["tools"]
        self.assertEqual(tools, [{"type": "deepseek_web_search"}])
        self.assertEqual(Config(provider="openai", max_retries=0).native_search_tool, "web_search")

    def test_deepseek_chat_keeps_local_search(self):
        config = Config(provider="deepseek", api_mode="chat", max_retries=0)
        self.assertFalse(config.native_search)
        body = ChatClient(config, "synthetic-key")._payload([], SEARCH, True)
        self.assertEqual(body["tools"][0]["type"], "function")

    def test_deepseek_stream_with_failed_step_completes(self):
        client = ChatClient(Config(provider="deepseek", api_mode="responses", max_retries=0), "synthetic-key")
        client.notice = Mock()
        events = completed(DEEPSEEK_SEARCH, DEEPSEEK_PAGE, DEEPSEEK_FAILED, DEEPSEEK_MESSAGE)
        with patch.object(client._opener, "open", return_value=events):
            msg = client.complete([], SEARCH)["choices"][0]["message"]
        self.assertEqual(msg["content"], "A harness wraps an LLM.")
        self.assertIn("来源 · Code as Agent Harness https://ar5iv.labs.arxiv.org/html/2605.18747", msg["search_notes"])
        self.assertNotIn("tool_calls", msg)
        # Server steps never replay as executable input.
        replay = client._payload([msg], [], False)["input"]
        self.assertFalse(any(i.get("type") == "web_search_call" for i in replay))

    def test_claude_gateway_stream_keeps_sources(self):
        client = ChatClient(Config(provider="openai", model="claude-opus-5-5", max_retries=0), "synthetic-key")
        client.notice = Mock()
        with patch.object(client._opener, "open", return_value=completed(CLAUDE_CALL, CLAUDE_MESSAGE)):
            msg = client.complete([], SEARCH)["choices"][0]["message"]
        client.notice.assert_called_once()
        self.assertEqual(len([n for n in msg["search_notes"] if n.startswith("来源")]), 2)

    def test_phaseless_lead_in_is_split_from_answer(self):
        lead = dict(CLAUDE_MESSAGE, id="msg_0", content=[{"type": "output_text", "text": "我先搜一下。"}])
        client = ChatClient(Config(provider="openai", model="claude-opus-5-5", max_retries=0), "synthetic-key")
        client.notice = Mock()
        with patch.object(client._opener, "open", return_value=completed(lead, CLAUDE_CALL, CLAUDE_MESSAGE)):
            msg = client.complete([], SEARCH)["choices"][0]["message"]
        self.assertEqual(msg["search_lead"], "我先搜一下。")
        self.assertEqual(msg["content"], "A harness is the runtime.")
        # Both messages still replay so the model sees its own lead-in.
        replay = client._payload([msg], [], False)["input"]
        self.assertEqual([i["content"] for i in replay if i.get("type") == "message"],
                         ["我先搜一下。", "A harness is the runtime."])

    def test_text_without_search_is_not_split(self):
        from miniagent.responses import project_items
        first = dict(CLAUDE_MESSAGE, content=[{"type": "output_text", "text": "one"}])
        msg, _ = project_items([first, CLAUDE_MESSAGE, CLAUDE_CALL])
        self.assertNotIn("search_lead", msg)
        self.assertEqual(msg["content"], "one\n\nA harness is the runtime.")


class NativeSearchDisplay(unittest.TestCase):
    def test_empty_native_search_says_no_sources(self):
        record = search_note_record(["模型调用了厂商自带搜索 · harness"])
        text = "".join(t for _, t in tool_fragments(record))
        self.assertIn("来源信息不可用", text)
        self.assertIn("状态未知", text)
        self.assertNotIn("0 条结果", text)
        record = search_note_record(["模型调用了厂商自带搜索 · harness", "来源 · A https://a.org"])
        self.assertIn("1 条结果", "".join(t for _, t in tool_fragments(record)))

    def test_live_card_replaces_progress_and_precedes_reply(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        ui.begin_request()
        ui.notice("模型正在使用厂商自带搜索…")
        ui.stream("answer")
        ui.reconcile_preview("answer")
        ui.search_record(["模型调用了厂商自带搜索 · harness", "来源 · A https://a.org"])
        tail = ui.events[ui._request_start_index:]
        self.assertIsInstance(tail[0], ToolRecord)
        self.assertTrue(isinstance(tail[1], TextRecord) and tail[1].markdown)
        self.assertFalse(any(isinstance(e, TextRecord) and "厂商自带搜索" in e.text for e in tail))

    def test_lead_in_card_and_answer_are_separate_records(self):
        from miniagent.reply import ReplyDisplay
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        display = ReplyDisplay(ui, Config(provider="openai", max_retries=0), [])
        display.callbacks()
        ui.stream("我先搜一下。\n\nanswer")
        display.reconcile({"content": "answer", "search_lead": "我先搜一下。",
                           "search_notes": ["模型调用了厂商自带搜索 · harness"]}, True)
        tail = ui.events[ui._request_start_index:]
        self.assertEqual([type(e).__name__ for e in tail], ["TextRecord", "ToolRecord", "TextRecord"])
        self.assertEqual((tail[0].text.strip(), tail[2].text.strip()), ("我先搜一下。", "answer"))

    def test_restored_card_precedes_reply(self):
        browser = BrowserUI("ask")
        self.addCleanup(browser.close)
        browser.restore([{"role": "assistant", "content": "answer",
                          "search_lead": "lead",
                          "search_notes": ["模型调用了厂商自带搜索 · harness"]}])
        kinds = [row["kind"] for row in browser.transcript()["events"]]
        self.assertLess(kinds.index("tool"), max(i for i, k in enumerate(kinds) if k != "tool"))
        self.assertGreater(kinds.index("tool"), 0)


if __name__ == "__main__":
    unittest.main()
