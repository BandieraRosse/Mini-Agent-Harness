"""Protocol routing, capability negotiation and local-only metadata."""
import io
import json
import unittest
import urllib.error
from dataclasses import replace
from unittest.mock import patch, Mock

from miniagent.api import APIError, ChatClient
from miniagent.budget import request_size
from miniagent.config import Config
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.reply import thought
from miniagent.security import Redactor
from miniagent.tools.registry import SCHEMAS
from miniagent.tools.web import WebTools
from miniagent.ui import Terminal


SEARCH = [t for t in SCHEMAS if t["function"]["name"] == "web_search"]
MESSAGE = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
CHAT = {"choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]}


def rejected(detail, status=400):
    data = json.dumps({"error": {"message": detail}}).encode()
    return urllib.error.HTTPError("https://example.org", status, "error", {}, io.BytesIO(data))


def response(*items):
    return io.BytesIO(json.dumps({"status": "completed", "output": list(items) or [MESSAGE]}).encode())


def stream(*events):
    return io.BytesIO("".join(f"data: {json.dumps(e)}\n\n" for e in events).encode())


class ProtocolModes(unittest.TestCase):
    def setUp(self):
        self.config = Config(provider="openai", model="test-model", max_retries=0)
        self.client = ChatClient(self.config, "synthetic-key")

    def test_endpoint_decides_protocol_for_any_model(self):
        for base, native in (("https://api.openai.com", True), ("https://124.221.221.10:8443", True),
                             ("https://124.221.221.10:8445/v1", False), ("https://example.com", False)):
            c = replace(self.config, base_url=base)
            self.assertEqual(c.uses_responses, native)
            self.assertTrue(replace(c, api_mode="responses").uses_responses)
            self.assertFalse(replace(c, api_mode="chat").uses_responses)
        self.assertTrue(Config(model="future", base_url="https://example.org/responses").uses_responses)

    def test_endpoint_fallback_reencodes_and_remembers_only_in_client(self):
        replies = [rejected("Responses endpoint not found", 404),
                   *[io.BytesIO(json.dumps(CHAT).encode()) for _ in range(2)]]
        with patch.object(self.client._opener, "open", side_effect=replies) as send:
            for _ in range(2):
                text = []
                self.client.complete([], SEARCH, stream=False, on_text=text.append)
                self.assertEqual(text, ["ok"])
        first, second, last = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertEqual(first["tools"], [{"type": "web_search"}])
        self.assertIn("messages", second)
        self.assertEqual(second["tools"], SEARCH)
        self.assertEqual(second, last)
        self.assertTrue(self.config.uses_responses)
        self.assertFalse(self.client.config.uses_responses)

    def test_no_protocol_retry_on_model_auth_or_explicit_protocol(self):
        for mode, detail, code in (("auto", "model not found", 404), ("auto", "Responses not supported", 403),
                                   ("responses", "Responses not supported", 400)):
            client = ChatClient(replace(self.config, api_mode=mode), "synthetic-key")
            with patch.object(client._opener, "open", side_effect=rejected(detail, code)) as send:
                with self.assertRaises(APIError):
                    client.complete([])
                self.assertEqual(send.call_count, 1)

    def test_parameter_retries_are_independent(self):
        replies = [rejected("reasoning.summary unsupported"), rejected("web_search not supported"),
                   response(), response()]
        with patch.object(self.client._opener, "open", side_effect=replies) as send:
            for _ in range(2):
                self.client.complete([], SEARCH, stream=False)
        first, second, third, last = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertIn("summary", first["reasoning"])
        self.assertNotIn("reasoning", second)
        self.assertEqual(second["tools"], [{"type": "web_search"}])
        self.assertEqual(third["tools"][0]["type"], "function")
        self.assertEqual(last, third)

    def test_compaction_compatibility_does_not_change_regular_requests(self):
        tool = [{"type": "function", "function": {"name": "compact_context", "parameters": {}}}]
        call = {"type": "function_call", "name": "compact_context", "call_id": "c", "arguments": "{}"}
        replies = [rejected('tool_choice: type "tool" and "any" are not supported for this model.'),
                   response(call), response(call), response()]
        with patch.object(self.client._opener, "open", side_effect=replies) as send:
            for _ in range(2):
                self.client.complete([], tool, stream=False, compaction_limit=500)
            self.client.complete([], SEARCH, stream=False)
        first, second, third, last = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertIn("tool_choice", first)
        self.assertNotIn("tool_choice", second)
        self.assertNotIn("reasoning", second)
        self.assertEqual(second["max_output_tokens"], 500)
        self.assertEqual(second, third)
        self.assertIn("summary", last["reasoning"])

    def test_media_and_approval_routing_are_request_local(self):
        media = [{"role": "user", "content": "clip", "input_images": ["data:audio/wav;base64,AAAA"]}]
        body = self.client._payload(media, SEARCH, True)
        self.assertEqual(body["messages"][0]["content"][1]["type"], "input_audio")
        self.assertEqual(body["tools"], SEARCH)
        self.client.ask_mode = lambda: True
        self.assertEqual(self.client._payload([], SEARCH, True)["tools"][0]["type"], "function")
        self.client.ask_mode = lambda: False
        self.assertEqual(self.client._payload([], SEARCH, True)["tools"], [{"type": "web_search"}])
        self.assertNotIn("tools", self.client._payload([], [], True))

    def test_native_search_has_citations_but_no_local_calls_or_replay(self):
        item = {"type": "web_search_call", "action": {"query": "python"}, "status": "completed"}
        refs = [{"type": "url_citation", "url": url} for url in ("https://python.org", "javascript:alert(1)")]
        answer = {**MESSAGE, "content": [{**MESSAGE["content"][0], "annotations": refs}]}
        events = stream({"type": "response.output_item.added", "item": item},
                        {"type": "response.completed", "response": {"status": "completed", "output": [item, answer]}})
        self.client.notice = Mock()
        with patch.object(self.client._opener, "open", return_value=events):
            msg = self.client.complete([], SEARCH)["choices"][0]["message"]
        self.client.notice.assert_called_once()
        self.assertNotIn("tool_calls", msg)
        self.assertEqual(msg["search_notes"], ["模型调用了厂商自带搜索 · python", "来源 · https://python.org"])
        self.assertEqual(self.client._payload([msg], [], False)["input"], [MESSAGE])

    def test_auto_search_uses_bing_even_with_exa_key(self):
        web = WebTools()
        web.search_mode, web.exa_key = "auto", "configured"
        web.search_notice = Mock()
        with patch.object(web, "_bing_search") as bing:
            web._search_engine("python", None, 2, "auto")
        bing.assert_called_once()
        web.search_notice.assert_called_once_with("MiniAgent 回退到 Bing 搜索")

    def test_done_only_thought_and_display_modes(self):
        events = stream({"type": "response.reasoning_text.done", "text": "step"},
                        {"type": "response.completed", "response": {"status": "completed", "output": [MESSAGE]}})
        parts = []
        with patch.object(self.client._opener, "open", return_value=events):
            msg = self.client.complete([], on_reasoning=parts.append)["choices"][0]["message"]
        self.assertEqual(parts, ["step"])
        self.assertEqual(thought(msg, "auto"), ("step", True))
        self.assertEqual(thought(msg, "off"), (None, False))
        self.assertEqual(thought(dict(msg, reasoning_summary="short"), "summary"), ("short", False))

    def test_cross_model_replay_and_budget_exclude_foreign_thought(self):
        text = "synthetic reasoning " * 1000
        item = {"type": "reasoning", "content": [{"type": "reasoning_text", "text": text}]}
        with patch.object(self.client._opener, "open", return_value=response(item, MESSAGE)):
            msg = self.client.complete([], stream=False)["choices"][0]["message"]
        self.assertEqual(self.client._payload([msg], [], True)["input"], [item, MESSAGE])
        other = replace(self.config, model="other")
        body = ChatClient(other, "synthetic-key")._payload([msg], [], True)
        self.assertEqual(body["input"], [MESSAGE])
        self.assertLess(request_size([msg], [], other), request_size([msg], [], self.config))

    def test_encrypted_reasoning_replays_same_model_and_strips_on_switch(self):
        gemini = Config(provider="openai", model="gemini-4-neon-xhigh", max_retries=0)
        client = ChatClient(gemini, "synthetic-key")
        lead = {
            "id": "rs_gem_1",
            "type": "reasoning",
            "encrypted_content": "CiQ_gemini_thought_signature",
            "summary": [{"type": "summary_text", "text": "Inspect files first."}],
        }
        call = {"type": "function_call", "call_id": "call_1", "name": "read_file", "arguments": '{"path":"a.py"}'}
        detached = {"id": "rs_gem_2", "type": "reasoning", "encrypted_content": "CiQ_detached_sig"}
        with patch.object(client._opener, "open", return_value=response(lead, call, detached)):
            msg = client.complete([], stream=False)["choices"][0]["message"]
        self.assertEqual(msg["reasoning_summary"], "Inspect files first.")
        self.assertNotIn("reasoning_content", msg)
        self.assertIn("reasoning_source", msg)
        expected_detached = {**detached, "summary": []}
        self.assertEqual(msg["responses_items"], [lead, call, expected_detached])
        # Same model preserves item order including detached reasoning.
        same_input = client._payload([msg], [], True)["input"]
        self.assertEqual(same_input, [lead, call, expected_detached])
        # Switching models strips encrypted reasoning while preserving calls.
        other_client = ChatClient(replace(gemini, model="gpt-6.3-astra"), "synthetic-key")
        self.assertEqual(other_client._payload([msg], [], True)["input"], [call])

        # Codex-style reasoning with empty content: [] preserves encrypted state without empty content.
        codex_item = {
            "id": "rs_codex_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "Planning patch."}],
            "encrypted_content": "gAAAAAB_codex_blob",
            "content": [],
        }
        codex = ChatClient(Config(provider="openai", model="gpt-6.3-astra", max_retries=0), "synthetic-key")
        with patch.object(codex._opener, "open", return_value=response(codex_item, MESSAGE)):
            codex_msg = codex.complete([], stream=False)["choices"][0]["message"]
        expected_codex = {k: v for k, v in codex_item.items() if k != "content"}
        self.assertNotIn("reasoning_content", codex_msg)
        self.assertEqual(codex_msg["responses_items"], [expected_codex, MESSAGE])
        self.assertEqual(codex._payload([codex_msg], [], True)["input"], [expected_codex, MESSAGE])
        self.assertEqual(client._payload([codex_msg], [], True)["input"], [MESSAGE])

    def test_encrypted_reasoning_validation_redaction_and_stream_replay(self):
        from miniagent.responses import project_items

        # Summary-only and empty-content reasoning items are not replayed.
        msg, items = project_items([
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Only summary."}]},
            {"type": "reasoning", "content": []},
            MESSAGE,
        ])
        self.assertEqual(msg["reasoning_summary"], "Only summary.")
        self.assertNotIn("reasoning_content", msg)
        self.assertEqual(items, [MESSAGE])
        for bad in ({"type": "reasoning", "encrypted_content": 123}, {"type": "reasoning", "id": 99}):
            with self.assertRaises(ValueError):
                project_items([bad, MESSAGE])

        # Redactor preserves base64 substrings resembling sk- while still scrubbing known secrets.
        redact = Redactor("actual-secret-token")
        resembles_key = "abc+" + "sk-" + ("A1b2C3d4" * 3) + "/xyz"
        opaque = {"type": "reasoning", "id": "rs_1", "encrypted_content": resembles_key}
        self.assertEqual(redact.value(opaque)["encrypted_content"], opaque["encrypted_content"])
        self.assertIn("[REDACTED]", redact.value({"text": resembles_key})["text"])
        leaked = {"type": "reasoning", "id": "rs_2", "encrypted_content": "prefix-actual-secret-token-suffix"}
        self.assertEqual(redact.value(leaked)["encrypted_content"], "prefix-[REDACTED]-suffix")

        # Streamed reasoning_text delta does not break encrypted_content canonical replay.
        enc = {"id": "rs_stream", "type": "reasoning", "encrypted_content": "enc_blob", "summary": []}
        events = stream(
            {"type": "response.reasoning_text.delta", "delta": "streamed note"},
            {"type": "response.completed", "response": {"status": "completed", "output": [enc, MESSAGE]}},
        )
        with patch.object(self.client._opener, "open", return_value=events):
            streamed = self.client.complete([])["choices"][0]["message"]
        self.assertEqual(self.client._payload([streamed], [], True)["input"], [enc, MESSAGE])

    def test_encrypted_reasoning_include_opt_in_and_fallback(self):
        # DeepSeek official omits include; OpenAI Responses includes encrypted_content.
        ds = ChatClient(Config(provider="deepseek", max_retries=0), "synthetic-key")
        self.assertNotIn("include", ds._payload([], [], True))
        self.assertEqual(self.client._payload([], [], True)["include"], ["reasoning.encrypted_content"])

        # DeepSeek official Responses keeps plaintext reasoning without sending server id back,
        # and still replays across turns (both output item and stream-only fallback).
        ds_reasoning = {
            "id": "rs_ds_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "Checking."}],
            "content": [{"type": "reasoning_text", "text": "DeepSeek chain of thought."}],
        }
        with patch.object(ds._opener, "open", return_value=response(ds_reasoning, MESSAGE)):
            ds_msg = ds.complete([], stream=False)["choices"][0]["message"]
        self.assertEqual(ds_msg["reasoning_content"], "DeepSeek chain of thought.")
        self.assertEqual(ds_msg["reasoning_summary"], "Checking.")
        self.assertIn("reasoning_source", ds_msg)
        expected_ds = {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "DeepSeek chain of thought."}]}
        self.assertEqual(ds_msg["responses_items"], [expected_ds, MESSAGE])
        self.assertEqual(ds._payload([ds_msg], [], True)["input"], [expected_ds, MESSAGE])
        ds_chat = ChatClient(Config(provider="deepseek", api_mode="chat", max_retries=0), "synthetic-key")
        self.assertEqual(ds_chat._payload([ds_msg], [], True)["messages"][0]["reasoning_content"],
                         "DeepSeek chain of thought.")
        ds_other = ChatClient(Config(provider="deepseek", model="deepseek-other", max_retries=0), "synthetic-key")
        self.assertEqual(ds_other._payload([ds_msg], [], True)["input"], [MESSAGE])

        # Rejected encrypted_content / include falls back and is remembered by the client.
        replies = [
            rejected("Invalid value: 'reasoning.encrypted_content' is not supported"),
            response(),
            response(),
        ]
        with patch.object(self.client._opener, "open", side_effect=replies) as send:
            self.client.complete([], stream=False)
            self.client.complete([], stream=False)
        first, second, third = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertEqual(first["include"], ["reasoning.encrypted_content"])
        self.assertNotIn("include", second)
        self.assertNotIn("include", third)

        # Rejected 'include' parameter name also falls back, while unrelated prose mentioning 'include' does not.
        arg_client = ChatClient(self.config, "synthetic-key")
        with patch.object(arg_client._opener, "open", side_effect=[
            rejected("Unrecognized request argument supplied: include"),
            response(),
        ]) as send:
            arg_client.complete([], stream=False)
        _, arg_retried = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertNotIn("include", arg_retried)

        prose_client = ChatClient(self.config, "synthetic-key")
        with patch.object(prose_client._opener, "open", side_effect=rejected(
            "Invalid parameter; supported options include 'concise'"
        )) as send:
            with self.assertRaises(APIError):
                prose_client.complete([], stream=False)
        send.assert_called_once()

        client = ChatClient(self.config, "synthetic-key")
        replies = [
            rejected("Invalid reasoning.summary; supported options include 'concise'"),
            response(),
        ]
        with patch.object(client._opener, "open", side_effect=replies) as send:
            client.complete([], stream=False)
        _, retried = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertNotIn("reasoning", retried)
        self.assertEqual(retried["include"], ["reasoning.encrypted_content"])

        # Compaction omits encrypted_content include even before fallback.
        tool = [{"type": "function", "function": {"name": "compact_context", "parameters": {}}}]
        call = {"type": "function_call", "name": "compact_context", "call_id": "c", "arguments": "{}"}
        compact_client = ChatClient(self.config, "synthetic-key")
        with patch.object(compact_client._opener, "open", return_value=response(call)) as send:
            compact_client.complete([], tool, stream=False, compaction_limit=500)
        sent = json.loads(send.call_args.args[0].data)
        self.assertNotIn("include", sent)

    def test_gemini_keeps_local_web_search_and_runs_isolated_google_search(self):
        gemini = Config(provider="openai", model="gemini-4-neon-xhigh", max_retries=0)
        self.assertTrue(gemini.is_gemini)
        self.assertFalse(gemini.native_search)
        self.assertFalse(replace(gemini, search_mode="native").native_search)
        client = ChatClient(gemini, "synthetic-key")
        self.assertEqual(client._payload([], SEARCH, True)["tools"][0]["type"], "function")
        ws_item = {
            "type": "web_search_call",
            "status": "completed",
            "action": {
                "query": "python latest",
                "queries": ["python latest", "python.org downloads"],
                "sources": [{"type": "url", "url": "https://www.python.org/downloads/"}],
            },
        }
        ans_item = {
            "type": "message",
            "role": "assistant",
            "content": [{
                "type": "output_text",
                "text": "Python 3.15.3 is the latest stable release.",
                "annotations": [{"type": "url_citation", "title": "Download Python", "url": "https://www.python.org/downloads/"}],
            }],
        }
        with patch.object(client._opener, "open", return_value=response(ws_item, ans_item)) as send:
            data = client.native_web_search("python latest", domains=["python.org"], max_results=3)
        sent = json.loads(send.call_args.args[0].data)
        self.assertEqual(sent["tools"], [{"type": "web_search"}])
        self.assertFalse(sent["stream"])
        self.assertTrue(data["searched"])
        self.assertEqual(data["queries"], ["python latest", "python.org downloads"])
        self.assertEqual(data["sources"], [{"url": "https://www.python.org/downloads/", "title": "Download Python"}])
        self.assertIn("3.15.3", data["summary"])

    def test_gemini_auto_search_uses_google_and_falls_back_to_bing(self):
        web = WebTools()
        web.search_mode = "auto"
        web.redact = lambda s: s
        web.permission_mode = lambda: "trust"
        web._check_cancelled = lambda: None
        web.search_notice = Mock()
        gemini = Config(provider="openai", model="gemini-4-neon-xhigh", max_retries=0)
        fake_client = Mock(config=gemini)
        fake_client.native_web_search.return_value = {
            "searched": True,
            "queries": ["python release"],
            "sources": [{"url": "https://www.python.org/downloads/", "title": "Python Downloads"}],
            "summary": "Latest release is Python 3.15.3.",
        }
        web.native_search_client = lambda: fake_client
        result = web._search_engine("python", None, 5, "auto")
        self.assertEqual(result["provider"], "google")
        self.assertEqual(result["results"][0]["url"], "https://www.python.org/downloads/")
        self.assertIn("3.15.3", result["summary"])
        web.search_notice.assert_not_called()

        fake_client.native_web_search.side_effect = APIError("gateway error")
        with patch.object(web, "_bing_search", return_value={"ok": True, "provider": "bing", "results": []}) as bing:
            fallback = web._search_engine("python", None, 5, "auto")
        self.assertEqual(fallback["provider"], "bing")
        bing.assert_called_once()
        web.search_notice.assert_called_once_with("MiniAgent 回退到 Bing 搜索")

    def test_search_records_render_and_toggle_fold_state(self):
        result = {
            "ok": True,
            "provider": "google",
            "queries_used": ["mini agent harness", "codex cli"],
            "summary": "Line 1\nLine 2\nLine 3\nLine 4",
            "results": [{"title": "Docs", "url": "https://example.org/docs", "snippet": "Details"}],
        }
        record = ToolRecord("web_search", {"query": "mini agent"}, result)
        compact = tool_fragments(record, detailed=False, interactive=True)
        compact_text = "".join(t for _, t in compact)
        self.assertIn("Web search · Google", compact_text)
        self.assertTrue(any(style == "class:fold" for style, _ in compact))
        expanded = "".join(t for _, t in tool_fragments(record, detailed=True, interactive=True))
        self.assertIn("搜索摘要", expanded)
        self.assertIn("https://example.org/docs", expanded)

        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        notes = ["模型调用了厂商自带搜索 · python", "来源 · Python https://python.org"]
        ui.search_record(notes)
        self.assertIsInstance(ui.events[-1], ToolRecord)
        self.assertFalse(ui.events[-1].expanded)
        ui.toggle_record(ui.events[-1])
        self.assertTrue(ui.events[-1].expanded)
        ui.toggle_record(ui.events[-1])
        self.assertFalse(ui.events[-1].expanded)

    def test_prompt_cache_key_sent_omitted_on_deepseek_and_falls_back(self):
        self.client.prompt_cache_key = "miniagent-0123456789abcdef01234567"
        replies = [rejected("Unknown parameter: 'prompt_cache_key'"), response(), response()]
        with patch.object(self.client._opener, "open", side_effect=replies) as send:
            self.client.complete([], stream=False)
            self.client.complete([], stream=False)
        first, second, third = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertEqual(first["prompt_cache_key"], "miniagent-0123456789abcdef01234567")
        self.assertNotIn("prompt_cache_key", second)
        self.assertNotIn("prompt_cache_key", third)
        self.assertIn("prompt_cache_key", self.client.disabled)

        deepseek = ChatClient(Config(provider="deepseek", api_mode="responses", max_retries=0), "synthetic-key")
        deepseek.prompt_cache_key = "miniagent-0123456789abcdef01234567"
        self.assertNotIn("prompt_cache_key", deepseek._payload([], [], False))

    def test_budget_request_size_excludes_opaque_encrypted_content(self):
        from miniagent.capabilities import source
        plain_msg = {"role": "assistant", "content": "done", "phase": "final_answer",
                     "reasoning_source": source(self.config),
                     "responses_items": [
                         {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "A" * 60_000},
                         {"type": "message", "role": "assistant", "phase": "final_answer",
                          "content": [{"type": "output_text", "text": "done"}]},
                     ]}
        bare_msg = {"role": "assistant", "content": "done", "phase": "final_answer"}
        with_enc = request_size([plain_msg], [], self.config)
        without_enc = request_size([bare_msg], [], self.config)
        self.assertLess(with_enc - without_enc, 200)
