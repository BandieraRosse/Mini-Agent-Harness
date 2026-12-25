"""Tests for OpenAI PUA inline citation resolution and graceful degradation."""
import io
import json
import unittest
from unittest.mock import Mock, patch

from miniagent import chat, responses
from miniagent.api import ChatClient
from miniagent.config import Config
from miniagent.inline_markup import (
    AssistantStreamFilter,
    MAX_STREAM_HOLD,
    StreamMarkupFilter,
    resolve_inline_citations,
    sanitize_for_replay,
    sanitize_inline_markup,
)
from miniagent.markdown_display import markdown_fragments
from miniagent.reply import ReplyDisplay
from miniagent.security import Redactor
from miniagent.tools.registry import SCHEMAS
from miniagent.transcript import SummaryRecord, TextRecord
from miniagent.ui import Terminal
from miniagent.web import BrowserUI


CITE_TWO = "\ue200cite\ue202turn868028view0\ue202turn721290view0\ue201"
CITE_ONE = "\ue200cite\ue202turn1view0\ue201"
FILECITE = "\ue200filecite\ue202turn2file0\ue201"
ENTITY = '\ue200entity\ue202["organization","OpenAI",0]\ue201'
NAVLIST = "\ue200navlist\ue202items\ue201"
IMAGE_GROUP = "\ue200image_group\ue202img0\ue201"
SEARCH = [t for t in SCHEMAS if t["function"]["name"] == "web_search"]


def _sse(*events):
    return io.BytesIO("".join(f"data: {json.dumps(e)}\n\n" for e in events).encode("utf-8"))


class InlineCitationResolutionTests(unittest.TestCase):
    def test_exact_span_single_and_multi_source(self):
        text = f"Python 3.13 released.{CITE_TWO}"
        start = text.index("\ue200")
        end = len(text)
        annotations = [
            {"type": "url_citation", "start_index": start, "end_index": end,
             "title": "Python 3.13", "url": "https://www.python.org/downloads/release/python-3130/"},
            {"type": "url_citation", "start_index": start, "end_index": end,
             "title": "PEP 719", "url": "https://peps.python.org/pep-0719/"},
            # Duplicate URL should be deduplicated.
            {"type": "url_citation", "start_index": start, "end_index": end,
             "title": "Duplicate", "url": "https://peps.python.org/pep-0719/"},
        ]
        resolved = resolve_inline_citations(text, annotations)
        self.assertEqual(
            resolved,
            "Python 3.13 released. [Python 3.13](https://www.python.org/downloads/release/python-3130/), "
            "[PEP 719](https://peps.python.org/pep-0719/)",
        )
        # Markdown renderer should parse both links cleanly.
        frags = list(markdown_fragments(resolved))
        links = [t for style, t in frags if style == "class:md.link"]
        self.assertEqual(links, ["Python 3.13", "PEP 719"])

    def test_subspan_inside_single_cite_token(self):
        text = f"Fact{CITE_TWO}。"
        t1_start = text.index("turn868028view0")
        t1_end = t1_start + len("turn868028view0")
        t2_start = text.index("turn721290view0")
        t2_end = t2_start + len("turn721290view0")
        annotations = [
            {"type": "url_citation", "start_index": t1_start, "end_index": t1_end,
             "title": "", "url": "https://www.example.com/a"},
            {"type": "url_citation", "start_index": t2_start, "end_index": t2_end,
             "title": "Doc [B]\nLine", "url": "https://example.org/Python_(lang)"},
        ]
        resolved = resolve_inline_citations(text, annotations)
        self.assertEqual(
            resolved,
            "Fact [example.com](https://www.example.com/a), [Doc (B) Line](https://example.org/Python_%28lang%29)。",
        )
        links = [t for style, t in markdown_fragments(resolved) if style == "class:md.link"]
        self.assertEqual(links, ["example.com", "Doc (B) Line"])

    def test_preceding_span_ending_at_marker_start_or_end_without_stealing(self):
        text = f"First.{CITE_ONE} Second.{FILECITE}"
        c1_start = text.index(CITE_ONE)
        c2_end = len(text)
        annotations = [
            {"type": "url_citation", "start_index": 0, "end_index": c1_start,
             "title": "One", "url": "https://one.example"},
            {"type": "url_citation", "start_index": text.index("Second."), "end_index": c2_end,
             "title": "Two", "url": "https://two.example"},
        ]
        resolved = resolve_inline_citations(text, annotations)
        self.assertEqual(
            resolved,
            "First. [One](https://one.example) Second. [Two](https://two.example)",
        )

    def test_adjacent_markers_do_not_duplicate_preceding_annotation(self):
        text = f"Claim.{CITE_ONE}{FILECITE}"
        c1_end = text.index(FILECITE)
        annotations = [
            {"type": "url_citation", "start_index": 0, "end_index": c1_end,
             "title": "One", "url": "https://one.example"},
        ]
        resolved = resolve_inline_citations(text, annotations)
        # First marker resolves; second has no aligned annotation and stays for Level 2 strip.
        self.assertEqual(resolved, f"Claim. [One](https://one.example){FILECITE}")
        self.assertEqual(sanitize_inline_markup(resolved), "Claim. [One](https://one.example)")

    def test_unaligned_or_unsafe_annotations_leave_marker_for_degradation(self):
        text = f"Intro. Claim.{CITE_ONE}"
        start = text.index(CITE_ONE)
        end = len(text)
        annotations = [
            # Unaligned earlier span.
            {"type": "url_citation", "start_index": 0, "end_index": 5,
             "title": "Early", "url": "https://early.example"},
            # Unsafe URLs aligned to marker.
            {"type": "url_citation", "start_index": start, "end_index": end,
             "title": "Bad", "url": "javascript:alert(1)"},
            {"type": "url_citation", "start_index": start, "end_index": end,
             "title": "Creds", "url": "https://user:pass@example.com/secret"},
        ]
        self.assertEqual(resolve_inline_citations(text, annotations), text)
        self.assertEqual(sanitize_inline_markup(text), "Intro. Claim.")

    def test_code_blocks_and_inline_code_are_not_resolved(self):
        text = f"Example `{CITE_ONE}`\n```txt\n{CITE_ONE}\n```\n"
        start = text.index(CITE_ONE)
        annotations = [
            {"type": "url_citation", "start_index": start, "end_index": start + len(CITE_ONE),
             "title": "One", "url": "https://one.example"},
        ]
        self.assertEqual(resolve_inline_citations(text, annotations), text)


class InlineMarkupSanitizeTests(unittest.TestCase):
    def test_strip_metadata_and_unpack_entity_and_keep_unknown(self):
        unknown = "\ue200custom_future\ue202payload\ue201"
        bad_entity = "\ue200entity\ue202not-json\ue201"
        text = (
            f"Published by {ENTITY} {CITE_TWO}.\n"
            f"中文句末{CITE_ONE}。\n"
            f"Word {FILECITE} next {NAVLIST}{IMAGE_GROUP}!\n"
            f"    indented {CITE_ONE}\n"
            f"Keep {unknown} and {bad_entity}"
        )
        expected = (
            "Published by OpenAI.\n"
            "中文句末。\n"
            "Word next!\n"
            "    indented\n"
            f"Keep {unknown} and {bad_entity}"
        )
        self.assertEqual(sanitize_inline_markup(text), expected)

    def test_three_adjacent_stripped_tokens_clean_preceding_space(self):
        text = f"Result {CITE_ONE}{CITE_ONE}{FILECITE}."
        self.assertEqual(sanitize_inline_markup(text), "Result.")

    def test_preserves_fenced_and_inline_code_and_indentation(self):
        text = (
            f"Inline `{CITE_TWO}` and `{ENTITY}`\n"
            f"```python\nx = '{CITE_TWO}'\n```\n"
            f"~~~text\n{ENTITY}\n~~~\n"
            f"    {CITE_ONE} kept indent\n"
            f"Outside {CITE_TWO}."
        )
        expected = (
            f"Inline `{CITE_TWO}` and `{ENTITY}`\n"
            f"```python\nx = '{CITE_TWO}'\n```\n"
            f"~~~text\n{ENTITY}\n~~~\n"
            "     kept indent\n"
            "Outside."
        )
        self.assertEqual(sanitize_inline_markup(text), expected)

    def test_sanitize_for_replay_never_empties_message(self):
        self.assertEqual(sanitize_for_replay(CITE_TWO), CITE_TWO)
        self.assertEqual(sanitize_for_replay(f"Answer {CITE_TWO}."), "Answer.")


class StreamMarkupFilterTests(unittest.TestCase):
    def test_char_by_char_streaming_handles_tokens_entities_and_code(self):
        raw = (
            f"By {ENTITY} {CITE_TWO} next.\n"
            f"Code `{CITE_ONE}` ok.\n"
            f"```txt\n{CITE_TWO}\n```\n"
            f"After {FILECITE}!"
        )
        filt = StreamMarkupFilter()
        emitted = [filt.feed(ch) for ch in raw]
        emitted.append(filt.feed("", final=True))
        result = "".join(emitted)
        self.assertNotIn("\ue200cite", result.replace(f"`{CITE_ONE}`", "").replace(f"```txt\n{CITE_TWO}\n```", ""))
        self.assertIn("By OpenAI next.", result)
        self.assertIn(f"Code `{CITE_ONE}` ok.", result)
        self.assertIn(f"```txt\n{CITE_TWO}\n```", result)
        self.assertIn("After !", result)

    def test_unclosed_and_oversized_tokens_flush_without_data_loss(self):
        filt = StreamMarkupFilter()
        unclosed = "Prefix \ue200cite\ue202turn1"
        self.assertEqual(filt.feed(unclosed) + filt.feed("", final=True), unclosed)

        filt2 = StreamMarkupFilter()
        huge = "\ue200cite\ue202" + ("a" * (MAX_STREAM_HOLD + 20))
        self.assertEqual(filt2.feed(huge) + filt2.feed("", final=True), huge)

        filt3 = StreamMarkupFilter()
        nested = f"A \ue200broken {CITE_ONE} B"
        self.assertEqual(filt3.feed(nested) + filt3.feed("", final=True), "A \ue200broken B")

    def test_assistant_stream_filter_redacts_secrets_and_filters_markup_across_chunks(self):
        redact = Redactor("super-secret-value")
        filt = AssistantStreamFilter(redact)
        chunks = ["Key super-", f"secret-value {CITE_TWO} by ", '\ue200entity\ue202["org","Open', 'AI",0]\ue201']
        out = "".join(filt.feed(c) for c in chunks) + filt.feed("", final=True)
        self.assertEqual(out, "Key [REDACTED] by OpenAI")
        self.assertNotIn("super-secret-value", out)


class PipelineIntegrationTests(unittest.TestCase):
    def test_responses_resolves_aligned_citations_and_keeps_replay_consistent(self):
        text = f"Python 3.13 released.{CITE_TWO}"
        start = text.index("\ue200")
        output = [
            {"type": "web_search_call", "id": "ws_1", "status": "completed",
             "action": {"type": "search", "query": "python 3.13"}},
            {"type": "message", "id": "msg_1", "status": "completed", "role": "assistant", "phase": "final_answer",
             "content": [{"type": "output_text", "text": text, "annotations": [
                 {"type": "url_citation", "start_index": start, "end_index": len(text),
                  "title": "Python.org", "url": "https://www.python.org/downloads/"},
             ]}]},
        ]
        result = responses.completion({"status": "completed", "output": output})
        msg = result["choices"][0]["message"]
        self.assertEqual(msg["content"], "Python 3.13 released. [Python.org](https://www.python.org/downloads/)")
        # Replay uses canonical responses_items cleanly.
        cfg = Config(provider="openai", model="gpt-6.3-astra", max_retries=0)
        replayed = responses.payload(cfg, [msg], [], False)["input"]
        self.assertEqual(replayed[0]["content"], [{"type": "output_text", "text": msg["content"]}])
        # Native search card still receives the citation metadata.
        self.assertEqual(msg["native_search"]["citations"][0]["url"], "https://www.python.org/downloads/")
        # extract_web_search summary also resolves citations cleanly.
        extracted = responses.extract_web_search(output)
        self.assertEqual(extracted["summary"], msg["content"])

    def test_outbound_replay_sanitizes_leaked_assistant_markup_without_touching_user_or_stored(self):
        cfg = Config(provider="openai", model="gpt-6.3-astra", max_retries=0)
        user_msg = {"role": "user", "content": f"What is {CITE_TWO}?"}
        output = [
            {"type": "message", "id": "msg_1", "status": "completed", "role": "assistant", "phase": "final_answer",
             "content": [{"type": "output_text", "text": f"Leaked {CITE_TWO} from {ENTITY}.", "annotations": []}]},
        ]
        assistant_msg = responses.completion({"status": "completed", "output": output})["choices"][0]["message"]
        raw_stored = assistant_msg["content"]
        # Responses outbound payload cleans assistant copy, keeps user prompt intact, never mutates stored msg.
        resp_items = responses.payload(cfg, [user_msg, assistant_msg], [], False)["input"]
        self.assertEqual(resp_items[0]["content"], user_msg["content"])
        self.assertEqual(resp_items[1]["content"], [{"type": "output_text", "text": "Leaked from OpenAI."}])
        self.assertEqual(assistant_msg["content"], raw_stored)
        # Chat outbound payload also cleans assistant copy and preserves user prompt.
        chat_msgs = chat.payload(cfg, [user_msg, assistant_msg], [], False)["messages"]
        self.assertEqual(chat_msgs[0]["content"], user_msg["content"])
        self.assertEqual(chat_msgs[1]["content"], "[final_answer]\nLeaked from OpenAI.")
        self.assertEqual(assistant_msg["content"], raw_stored)

    def test_terminal_and_browser_stream_reconcile_restore_and_preserve_user_and_tools(self):
        for ui in (Terminal(Redactor(), plain=True), BrowserUI("trust")):
            if not isinstance(ui, BrowserUI):
                ui.editor = object()
            cfg = Config(provider="openai", model="gpt-6.3-astra", max_retries=0)
            client = ChatClient(cfg, "synthetic-key")
            client.notice = Mock()
            display = ReplyDisplay(ui, cfg, [])
            cbs = display.callbacks()
            raw = f"Answer {CITE_TWO} by {ENTITY}."
            events = [
                {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0,
                 "delta": f"Checking {CITE_ONE}."},
                {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "Answer \ue200cite\ue202turn868028"},
                {"type": "response.output_text.delta", "output_index": 1, "content_index": 0,
                 "delta": f"view0\ue202turn721290view0\ue201 by {ENTITY}."},
                {"type": "response.completed", "response": {"status": "completed", "output": [
                    {"type": "reasoning", "summary": [{"type": "summary_text", "text": f"Checking {CITE_ONE}."}], "content": None},
                    {"type": "message", "status": "completed", "role": "assistant", "phase": "final_answer",
                     "content": [{"type": "output_text", "text": raw, "annotations": []}]},
                ]}},
            ]
            with patch.object(client._opener, "open", return_value=_sse(*events)):
                res = client.complete([], SEARCH, **cbs, stream=True)
            msg = res["choices"][0]["message"]
            # During streaming preview, no raw PUA marker was displayed.
            self.assertNotIn("\ue200", ui.stream_record.text)
            display.finish_summary(msg, [])
            display.reconcile(msg, True)
            reply_texts = [e.text for e in ui.events if isinstance(e, TextRecord) and e.markdown]
            self.assertEqual(reply_texts[-1], "Answer by OpenAI.\n\n")
            # Restoring a session keeps user message intact while sanitizing assistant reply, summary & search_lead.
            restored_user = {"role": "user", "content": f"Explain {CITE_TWO}"}
            restored_assistant = {
                "role": "assistant",
                "content": f"Leaked {CITE_TWO}.",
                "search_lead": f"Searching {CITE_ONE}.",
                "reasoning_summary": f"Thought {CITE_ONE}.",
                "search_notes": ["模型调用了厂商自带搜索 · test"],
            }
            ui.restore([restored_user, restored_assistant])
            user_records = [e.text for e in ui.events if isinstance(e, TextRecord) and e.style == "user"]
            md_records = [e.text for e in ui.events if isinstance(e, TextRecord) and e.markdown]
            summary_records = [e.text for e in ui.events if isinstance(e, SummaryRecord)]
            self.assertIn(CITE_TWO, user_records[0])
            self.assertEqual(md_records, ["Searching.\n\n", "Leaked.\n\n"])
            self.assertEqual(summary_records, ["Thought."])
            # Tool outputs and tool argument streams must keep literal PUA characters intact.
            ui.tool_stream({"index": 0, "id": "c1", "name": "read_file",
                            "arguments": json.dumps({"path": CITE_ONE}, ensure_ascii=False)})
            self.assertIn(CITE_ONE, ui._stream_tool_arguments[0])
            ui.discard_tool_stream()


if __name__ == "__main__":
    unittest.main()
