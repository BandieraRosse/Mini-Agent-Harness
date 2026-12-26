import copy
import importlib.util
import json
import tempfile
import unittest
from tests.storage_case import StorageCase
from pathlib import Path
from unittest.mock import Mock
from types import SimpleNamespace

from miniagent.core import Agent
from miniagent.compaction import history_index
from miniagent.sessions import Session, validate_and_repair
from miniagent.budget import estimate_tokens, parse_observation


class CompressionTests(StorageCase):
    def test_manual_guidance_is_scoped_budgeted_and_restored(self):
        from miniagent.compact_display import restore_reports
        self.raw.append(dict(role="user", content="original"))
        self.reply()
        note = "优先保留设计决策\n不要遗漏测试"
        self.agent.compact(True, instructions=note)
        request = self.client.complete.call_args.args[0]
        self.assertIn(json.dumps(note, ensure_ascii=False), request[-1]["content"])
        self.assertEqual(len(self.raw), 1)
        self.assertEqual(restore_reports(self.session.data, str)[1][0].instructions, note)
        self.agent.compact(True)
        self.assertNotIn("优先保留设计决策", str(self.client.complete.call_args))
        self.assertNotIn("优先保留设计决策", str(self.session.recent_logs()))

    def test_oversized_guidance_keeps_original_context(self):
        self.raw.append(dict(role="user", content="prior"))
        before = copy.deepcopy(self.session.data)
        with self.assertRaisesRegex(ValueError, "缩短要求"):
            self.agent.compact(True, instructions="中" * 5000)
        self.assertEqual(self.session.data, before)
        self.client.complete.assert_not_called()

    def test_retry_only_sends_summary_and_keeps_first_selections(self):
        from dataclasses import replace
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.raw.extend([dict(role="user", content="private original"), dict(role="assistant", content="decision")])
        self.reply(summary="中"*6001, keep=[dict(id=2)])
        first = self.client.complete.return_value
        self.reply(summary="short")
        self.client.complete.side_effect = [first, self.client.complete.return_value]
        self.agent.compact(True)
        self.assertEqual(self.client.complete.call_count, 2)
        self.assertNotIn("private original", str(self.client.complete.call_args))
        self.assertTrue(self.session.data["summary"].endswith("short"))
        self.assertEqual(self.session.active_refs(), {1: None, 2: None})

    def test_fallback_skips_large_group_and_keeps_user(self):
        self.raw.extend([dict(role="user", content="字"*1200), dict(role="assistant", content="decision")])
        self.command("x"*30000)
        self.reply(summary="", users=[dict(id=1, ranges=[])])
        self.agent.compact(True)
        self.assertTrue(self.session.data["context_failure"])
        self.assertEqual(self.session.active_refs(), {1: None, 2: None})
        self.assertIn("already ran", self.session.data["context_observation"])

    def test_automatic_compression_uses_a_paired_preview_when_a_tool_overflows_the_window(self):
        self.agent.context_tokens = 32768
        self.raw.append(dict(role="user", content="preserve the original task"))
        self.command("unusually long output\n" * 5000)
        original = copy.deepcopy(self.raw)
        self.reply(summary="check the last command")
        self.assertTrue(self.agent.compact())
        self.client.complete.assert_called_once()
        request = self.client.complete.call_args.args[0]
        self.assertEqual(request[0]["content"], "preserve the original task")
        self.assertEqual(request[1]["tool_calls"][0]["id"], "cmd")
        preview = json.loads(request[2]["content"])
        self.assertTrue(preview["context_truncated"])
        self.assertEqual(preview["result_ref"], "cmd")
        self.assertIn("check the last command", self.session.data["summary"])
        self.assertFalse(self.session.data["context_failure"])
        self.assertEqual(self.raw, original)
        report = self.agent.ui.compaction.call_args.args[0]
        self.assertLess(report.target, self.agent.compaction_threshold())
        self.assertLessEqual(report.diagnostics["guard_estimate"] + 15000, self.agent.context_tokens)

    def test_automatic_compression_still_rejects_overflowing_protected_input(self):
        self.agent.context_tokens = 32768
        self.raw.append(dict(role="user", content="important " * 20000))
        before = copy.deepcopy(self.raw)
        with self.assertRaisesRegex(ValueError, "受保护上下文"):
            self.agent.compact()
        self.client.complete.assert_not_called()
        self.assertEqual(before, self.raw)

    def test_soft_limit_log_and_independent_selections(self):
        self.raw.append(dict(role="user", content="字"*1200))
        self.reply(summary="中"*4634, keep=[dict(id=99)], users="bad")
        self.agent.compact(True)
        self.client.complete.assert_called_once()
        log = json.loads((self.session.directory.parent / "logs/compact.log").read_text(encoding="utf-8"))
        self.assertEqual(log["status"], "degraded")
        self.assertEqual(log["keep_retry_skipped"], "no_candidates")
        self.assertEqual(log["keep_invalid"], 1)
        self.assertTrue(log["summary_over_soft_limit"])
        self.assertIn("invalid_compress_users", log["warnings"])
        self.assertEqual(self.session.active_refs(), {1: None})

    def test_keep_forms_and_duplicate_priority_preserve_visible_ranges(self):
        from miniagent.compaction import validated
        self.raw.extend(dict(role="assistant", content="a\nb\nc") for _ in range(4))
        refs = {1: None, 2: [[2, 2]], 3: None, 4: None}
        log = {}
        items = [1, {"id": 2, "ranges": []}, {"id": 3}, {"id": 4, "ranges": [[2, 3]]}, 4]
        self.assertEqual(validated(items, self.raw, refs, False, (), [], log),
                         {**refs, 4: [[2, 3]]})
        self.assertEqual(log["keep_duplicates"], 1)
        self.assertEqual(log["keep_invalid"], 0)
        self.assertEqual(log["keep_valid"], 4)
        self.assertEqual(validated([{"id": 2, "ranges": [[1, 2]]}, 2], self.raw, refs, False, (), []),
                         {2: [[2, 2]]})

    def test_repair_only_sends_index_and_uses_first_summary_and_states(self):
        from dataclasses import replace
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.raw.append(dict(role="user", content="task"))
        self.command("start" * 100 + "private middle" + "end" * 100)
        self.reply("first memory", keep=[1, 99, True, {"id": 3, "ranges": [[0, 1]]}],
                   states={"persistent": [1]})
        first = self.client.complete.return_value
        self.reply("ignore replacement", keep=[3], users=[dict(id=1, ranges=[])], states={"resolved": [1]})
        self.client.complete.side_effect = [first, {**self.client.complete.return_value, "usage": {"prompt_tokens": 91}}]
        self.agent.compact(True)
        self.assertEqual(self.client.complete.call_count, 2)
        args, kwargs = self.client.complete.call_args
        self.assertEqual(len(args[0]), 1)
        self.assertNotIn("private middle", str(args))
        self.assertNotIn("first memory", str(args))
        self.assertIn("invalid ranges", str(args))
        self.assertEqual(list(kwargs["tools"][0]["function"]["parameters"]["properties"]), ["keep"])
        self.assertTrue(self.session.data["summary"].endswith("first memory"))
        self.assertEqual(self.session.data["user_states"], {"1": "persistent"})
        self.assertEqual(self.session.active_refs(), {1: None, 2: None, 3: None})
        self.assertEqual(self.session.data["usage"]["compression"]["prompt"], 91)
        event = json.loads(self.session.recent_logs()[0])
        self.assertEqual(event["keep_invalid"], 4)
        self.assertEqual(event["keep_retained"], 1)
        self.assertEqual(event["keep_retry"]["keep_items"][0]["outcome"], "retained")
        self.assertEqual(event["status"], "success")

    def test_repair_failure_preserves_summary_and_sanitizes_log(self):
        self.raw.append(dict(role="assistant", content="private body"))
        self.reply("private memory", keep=["private", {"id": "private"}, {"id": 1, "ranges": [["private", 1]]}])
        self.client.complete.side_effect = [self.client.complete.return_value, TimeoutError("private error")]
        self.agent.compact(True)
        self.assertEqual(self.client.complete.call_count, 2)
        self.assertTrue(self.session.data["summary"].endswith("private memory"))
        self.assertFalse(self.session.data["context_failure"])
        self.assertNotIn("private", self.session.recent_logs()[0])
        event = json.loads(self.session.recent_logs()[0])
        self.assertEqual(event["status"], "degraded")
        self.assertEqual(event["keep_retry"]["error"], "TimeoutError")
        self.assertEqual([item["result"] for item in event["keep_items"]],
                         ["invalid item", "invalid ID", "invalid ranges"])

    def test_no_second_repair_or_retry_of_partial_selection(self):
        self.raw.append(dict(role="assistant", content="result"))
        self.reply(keep=[999])
        self.agent.compact(True)
        self.assertEqual(self.client.complete.call_count, 2)
        self.assertEqual(json.loads(self.session.recent_logs()[0])["status"], "degraded")
        self.reply(keep=[1, 999])
        self.agent.compact(True)
        self.assertEqual(self.client.complete.call_count, 3)
        event = json.loads(self.session.recent_logs()[0])
        self.assertEqual(event["status"], "degraded")
        self.assertEqual(event["keep_retained"], 1)

    def test_log_rotation_preserves_complete_events_within_byte_limit(self):
        path = self.session.directory.parent / "logs/compact.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((json.dumps({"old": "文" * 1700}, ensure_ascii=False) + "\n") * 100, encoding="utf-8")
        self.raw.append(dict(role="assistant", content="result"))
        self.reply(keep=[1] * 500)
        self.agent.compact(True)
        self.assertLessEqual(path.stat().st_size, 512 * 1024)
        events = list(map(json.loads, self.session.recent_logs(200)))
        self.assertEqual(events[0]["keep_duplicates"], 499)
        self.assertIn("old", events[-1])

    def test_calibration_uses_first_measurement_and_only_matching_prefix(self):
        c = self.agent.calibration
        config = self.client.config
        messages = [dict(role="user", content="中"*100)]
        schemas = [{"name": "read"}]
        size = estimate_tokens([*messages, schemas])
        c.observe(messages, schemas, config, {"prompt_tokens": 44})
        self.assertEqual(c.adjust(size, messages, config, schemas), 44)
        self.assertEqual(c.adjust(size + 100, messages + [{}], config, schemas), 144)
        self.assertEqual(c.adjust(size, [{}], config, schemas), size)
        self.assertEqual(c.adjust(size, messages, config, []), size)
        c.observe(messages, schemas, config, {"input_tokens": 700})
        self.assertEqual(c.adjust(size, messages, config, schemas), 700)
        config.model = "other"
        self.assertEqual(c.adjust(size, messages, config, schemas), size)

    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.session = Session(Path(directory.name), "deepseek", "test")
        self.addCleanup(self.session.close)
        self.client = Mock(config=SimpleNamespace(max_tokens=5000))
        self.agent = Agent(self.client, self.session, SimpleNamespace(schemas=[]), [], Mock())
        self.raw = self.session.messages

    def reply(self, summary="known facts", keep=(), users=(), states=None):
        args = json.dumps(dict(summary=summary, keep=keep, compress_users=users, user_states=states))
        self.client.complete.return_value = {"choices": [{"message": {"tool_calls": [
            {"function": {"name": "compact_context", "arguments": args}}]}}]}

    def test_responses_reply_counts_body_once_and_budgets_reasoning_separately(self):
        from miniagent.responses import project_items

        body = "文" * 2000
        message, items = project_items([
            {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "r" * 4500}]},
            {"type": "message", "role": "assistant", "phase": "final_answer",
             "content": [{"type": "output_text", "text": body}]},
        ])
        expected = estimate_tokens([message, []])
        message.update(responses_items=items, reply_seconds=3, reasoning_summary="summary")
        self.raw.append(message)
        self.assertGreater(estimate_tokens(message), 7000)
        self.assertEqual(self.agent.context_usage()[0], expected)
        self.assertEqual(self.agent._request_size(self.agent.request_messages()), expected)
        self.reply(keep=[dict(id=1)])
        self.agent.compact(True)
        report = {k: v for call in self.agent.ui.compaction.call_args_list for k, v in call.kwargs.items()}
        self.assertEqual(report["index"][0][2], 2000)
        self.assertEqual(report["stats"]["assistant"], (1, 2000))
        self.assertEqual(report["selections"], [(1, None, 2000)])
        self.assertEqual(report["retained"], 2000)
        self.assertEqual(report["sources"], {1: "近期消息"})
        self.assertEqual(self.agent.request_messages()[-1]["responses_items"], items)

    def test_responses_call_counts_arguments_once(self):
        from miniagent.responses import project_items

        message, items = project_items([{"type": "function_call", "call_id": "a",
                                         "name": "test", "arguments": json.dumps({"x": "a" * 7500})}])
        self.raw.extend([dict(message, responses_items=items), dict(role="tool", tool_call_id="a", content="ok")])
        self.reply()
        self.agent.compact(True)
        self.assertEqual(self.agent.ui.compaction.call_args.kwargs["sources"], {1: "近期消息", 2: "近期消息"})
        self.assertFalse(self.session.data["context_observation"])

    def test_request_budget_follows_protocol_when_switching_models(self):
        from miniagent.responses import project_items
        message, items = project_items([
            {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "r" * 6000}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "answer"}]},
        ])
        self.raw.append(dict(message, responses_items=items, responses_reasoning="r" * 6000))
        self.client.config.provider = "openai"
        self.client.config.uses_responses = False
        chat = [dict(role="assistant", content="answer"), []]
        self.assertEqual(self.agent.context_usage()[0], estimate_tokens(chat))
        self.agent.context_chars = 16000
        self.assertEqual(self.agent._request_size(self.agent.request_messages()), len(json.dumps(chat)))
        self.client.config.uses_responses = True
        self.assertEqual(self.agent.context_usage()[0], estimate_tokens([message, []]))
        self.assertEqual(self.agent._request_size(self.agent.request_messages()), len(json.dumps([message, []])))

    def test_user_body_excludes_attachment_metadata(self):
        self.raw.append(dict(role="user", content="abc", images={"hashes": ["a"*64], "destination": "b"*64}))
        self.reply()
        self.agent.compact(True)
        self.assertEqual(self.agent.ui.compaction.call_args.kwargs["retained"], 1)
        self.assertEqual(self.session.active_messages()[-1]["images"], self.raw[0]["images"])

    def test_edit_diff_does_not_consume_history_budgets(self):
        from dataclasses import replace
        call = dict(id="edit", type="function", function=dict(name="replace_text", arguments="{}"))
        result = dict(ok=True, path="file", changed=True, diff="+" * 30000)
        self.raw.extend([dict(role="assistant", content=None, tool_calls=[call]),
                         dict(role="tool", tool_call_id="edit", content=json.dumps(result))])
        expected = self.agent.tool_statistics()["edit"]["result"]
        for recent in (4000, 0):
            self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=recent)
            self.reply(keep=[dict(id=2)])
            self.agent.ui.reset_mock()
            self.agent.compact(True)
            report = {k: v for call in self.agent.ui.compaction.call_args_list for k, v in call.kwargs.items()}
            self.assertEqual(report["index"][1][2], expected)
            self.assertEqual(report["stats"]["tool"], (1, expected))
            self.assertEqual(report["selections"], [(2, None, expected)])
            self.assertEqual(report["retained"], expected + estimate_tokens([call]))
            self.assertEqual(report["sources"][2], "近期消息" if recent else "模型选取")
            self.assertEqual(json.loads(self.raw[1]["content"]), result)

    def test_long_task_roundtrip(self):
        for text in ("short instruction", "a" * 9000, "x"*30000+"\nconstraint\n"+"y"*30000+"\nend"):
            self.raw.append(dict(role="user", content=text))
        self.raw.append(dict(role="assistant", content="design\nwrong\nreason"))
        for i in range(100):
            call = dict(id=str(i), type="function", function=dict(name="test", arguments="{}"))
            self.raw.extend([dict(role="assistant", content=None, tool_calls=[call]),
                             dict(role="tool", tool_call_id=str(i), content="early fact\n"+"x"*256)])
        self.raw.append(dict(role="user", content="follow up"))
        archive = copy.deepcopy(self.raw)
        prefix = self.agent.request_messages()
        self.reply(keep=[dict(id=4,ranges=[[1,1],[3,3]]),dict(id=6,ranges=[[1,1]])],
                   users=[dict(id=3,ranges=[[2,2],[4,4]])], states={"resolved": [3]})
        self.agent.compact(True)
        self.assertEqual(self.client.complete.call_args.args[0][:-1], prefix)
        self.assertEqual(self.client.complete.call_count, 1)
        self.assertEqual(self.raw, archive)
        active = self.session.active_messages()
        self.assertEqual(validate_and_repair(active), active)
        self.assertEqual(active[1:3], archive[:2])
        self.assertIn('constraint',active[3]['content'])
        self.assertLess(len(active[3]['content']),100)
        self.assertNotIn('wrong', active[4]['content'])
        self.assertIn("early fact",active[6]['content'])
        self.assertLessEqual(estimate_tokens(history_index(self.raw,self.session.active_refs(),
                                                          self.agent.compaction_budgets)),4000)
        prefix = self.agent.request_messages()
        self.agent.ui.compaction.reset_mock()
        self.reply("new facts", users=[dict(id=3, ranges=[])])
        self.agent.compact(True)
        self.assertEqual(self.agent.ui.compaction.call_args_list[0].kwargs["review"], [2])
        self.assertEqual(prefix,self.client.complete.call_args.args[0][:-1])
        self.assertEqual(self.session.active_refs()[3],[[2,2],[4,4]])
        self.assertNotIn("known facts",str(self.session.active_messages()))
        restored = Session(self.session.workspace,"deepseek","test",save=False).load(self.session.data['id'])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_messages(),self.session.active_messages())

    def test_dense_index_preserves_all_ids(self):
        self.raw.extend(dict(role="user", content="ok") for _ in range(700))
        index = history_index(self.raw, self.session.active_refs(), self.agent.compaction_budgets)
        self.assertLessEqual(estimate_tokens(index), 4000)
        self.assertEqual(index.splitlines()[-1], "700|U|1|1|ok")
        self.assertEqual(len(index.splitlines()), 701)
        for msg in self.raw:
            msg["content"] = "大" * 32
        index = history_index(self.raw, self.session.active_refs(), self.agent.compaction_budgets)
        self.assertLessEqual(estimate_tokens(index), 4000)
        self.assertEqual(index.splitlines()[-1], "700|U|32|1")
        self.assertEqual(len(index.splitlines()), 701)

    def test_compact_log_records_attempts_without_payloads(self):
        from miniagent.budget import request_size
        from miniagent.compaction import compact_tool
        path = self.session.directory.parent / "logs/compact.log"
        self.raw.append(dict(role="user", content="private user data"))
        self.reply(summary="private summary")
        self.client.complete.return_value["usage"] = {"prompt_tokens": 1234, "private": "private data"}
        self.agent.compact(True)
        request = self.client.complete.call_args.args[0]
        self.client.complete.side_effect = TimeoutError("private detail")
        self.agent.compact(True)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("private", text)
        failed, success = map(json.loads, text.splitlines())
        self.assertEqual(failed["status"], "fallback")
        self.assertEqual(failed["reason"], "TimeoutError")
        self.assertEqual(success["status"], "success")
        self.assertEqual(success["usage"]["prompt"], 1234)
        self.assertEqual(success["request_estimate"], request_size(request, [compact_tool(self.agent.compaction_budgets)], self.client.config))
        self.assertEqual(success["summary_chars"], 15)
        self.session.enabled = False
        self.agent.compact(True)
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_unavailable_log_does_not_break_compaction(self):
        path = self.session.directory.parent / "logs/compact.log"
        path.mkdir(parents=True)
        self.raw.append(dict(role="user", content="keep"))
        self.reply()
        self.assertTrue(self.agent.compact(True))
        self.assertTrue(path.is_dir())
        self.assertFalse(self.session.data["context_failure"])

    def test_bad_ranges_and_duplicates_protect_user(self):
        self.raw.append(dict(role="user",content="x"*3200))
        for users in ([dict(id=1,ranges=[[0,2]])], [dict(id=1,ranges=[])]*2,
                      [dict(id=9,ranges=[])]):
            self.reply(users=users)
            self.agent.compact(True)
            self.assertEqual(self.session.active_messages()[-1],self.raw[0])

    def test_summary_characters_and_empty_selections(self):
        self.raw.append(dict(role="user", content="保留原文"))
        for length, extra in ((2667, {}), (3000, {"keep": None, "compress_users": {}}),
                              (4000, {"keep": [], "compress_users": None}), (4001, {}),
                              (4634, {"keep": "bad", "compress_users": 7}), (6000, {})):
            memory = "中" * length
            self.reply()
            function = self.client.complete.return_value["choices"][0]["message"]["tool_calls"][0]["function"]
            function["arguments"] = json.dumps(dict(summary=memory, **extra))
            self.agent.compact(True)
            self.assertFalse(self.session.data["context_failure"])
            self.assertTrue(self.session.data["summary"].endswith(memory))
            self.assertEqual(self.session.active_messages()[-1], self.raw[0])
        self.assertIn("建议不超过 4000 字符", self.client.complete.call_args.args[0][-1]["content"])

    def test_failure_checkpoint_only_records_current_usage_and_safe_reason(self):
        self.raw.append(dict(role="user", content="keep me"))
        for _ in range(2):
            self.reply(summary="密" * 6001)
            self.client.complete.return_value["usage"] = {"output_tokens": 3198}
            self.agent.compact(True)
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        failure = restored.data["compaction_failure"]
        self.assertIn("6001 字符", failure["reason"])
        self.assertEqual(failure["usage"]["completion"], 3198)
        self.assertNotIn("密", str(restored.data))
        self.client.complete.side_effect = TimeoutError("private response")
        self.agent.compact(True)
        self.assertEqual(self.session.data["compaction_failure"]["reason"], "TimeoutError")
        self.client.complete.side_effect = None
        self.reply()
        self.agent.compact(True)
        self.assertIsNone(self.session.data["compaction_failure"])

    def test_han_user_review_boundary(self):
        self.assertEqual(estimate_tokens("中文abc😀"), 5)
        self.raw.extend(dict(role="user", content="中" * n) for n in (1000, 1001, 1002))
        self.reply(users=[dict(id=i, ranges=[]) for i in (1, 2, 3)], states={"resolved": [1, 2, 3]})
        self.agent.compact(True)
        report = self.agent.ui.compaction.call_args_list[0].kwargs
        self.assertEqual(report["stats"]["user"], (3, 3003))
        self.assertEqual(report["review"], [2])
        self.assertEqual(self.session.active_refs(), {1: None, 3: None})

    def test_user_states_roundtrip_explicit_confirmation_and_archive(self):
        self.raw.extend(dict(role="user", content=t) for t in
                        ("已修复的旧问题", "保持兼容", "旧决定", "a", "b", "c", "d", "新请求"))
        original = copy.deepcopy(self.raw)
        choices = [dict(id=i, ranges=[]) for i in range(1, 9)]
        self.reply(states={"resolved": [1, 4], "persistent": [2], "superseded": [3]}, users=choices)
        self.agent.compact(True)
        self.assertEqual(list(self.session.active_refs()), [1, 2, 4, 5, 6, 7, 8])
        self.assertIn("仅供参考", self.session.active_messages()[0]["content"])
        self.assertEqual(self.session.active_messages()[1:], original[:2] + original[3:])
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.agent.session = restored
        self.reply(users=choices)
        self.agent.compact(True)
        index = self.client.complete.call_args.args[0][-1]["content"]
        self.assertIn("1 | UR |", index)
        self.assertIn("2 | UP |", index)
        self.assertNotIn("3 | US", index)
        self.assertEqual(restored.data["user_resolved_last"], [])
        self.reply(states={"resolved": [1, 4]}, users=choices)
        self.agent.compact(True)
        self.assertIn(1, restored.active_refs())
        self.agent.compact(True)
        self.assertNotIn(1, restored.active_refs())
        self.assertEqual(restored.data["user_states"], {"2": "persistent", "4": "resolved"})
        self.assertEqual(restored.messages, original)
        self.assertEqual(restored.data["compact_round"], 4)

    def test_bad_states_and_fallback_cannot_drop_history(self):
        self.raw.extend([dict(role="user", content="旧"*2000), dict(role="assistant", content="ok"),
                         dict(role="user", content="follow up")])
        self.reply(states={"resolved": [1]})
        self.agent.compact(True)
        for states in ({"resolved": [1, True, 2, 999], "active": [1]}, "bad"):
            self.reply(states=states, users=[dict(id=1, ranges=[])])
            self.agent.compact(True)
            self.assertIn(1, self.session.active_refs())
            self.assertEqual(self.session.data["user_states"], {"1": "resolved"})
        self.reply(summary="", states={"superseded": [1]}, users=[dict(id=1, ranges=[])])
        self.agent.compact(True)
        self.assertTrue(self.session.data["context_failure"])
        self.assertEqual(self.session.data["compact_round"], 3)
        self.assertEqual(self.session.data["user_states"], {"1": "resolved"})
        self.assertIn(1, self.session.active_refs())
        self.reply(states={"active": [1]}, users=[dict(id=1, ranges=[])])
        self.agent.compact(True)
        self.assertEqual(self.session.data["user_states"], {"1": "active"})
        self.assertNotIn("仅供参考", self.session.data["summary"])

    def test_user_pressure_recent_runtime_and_paused_tasks(self):
        self.session.data.update(paused_turns=[{"start": 0}], active_turn={"start": 2})
        self.raw.extend(dict(role="user", content=t) for t in
                        ["旧"*2100, "MiniAgent runtime: paused", "问"*1200, "a", "b", "c", "d", "e", "f"])
        self.raw.extend(dict(role="user", content="MiniAgent runtime: wait") for _ in range(6))
        self.reply(states={"superseded": list(range(1, 10))},
                   users=[dict(id=i, ranges=[]) for i in range(1, 10)])
        self.agent.compact(True)
        self.assertEqual(set(range(1, 16)) - self.session.active_refs().keys(), {4})
        self.assertNotIn("1", self.session.data["user_states"])
        self.assertNotIn("3", self.session.data["user_states"])
        log = self.agent.ui.compaction.call_args.args[0].diagnostics
        self.assertEqual((log["user_messages"], log["user_recent"], log["user_tokens_after"]), (8, 5, 3305))
        self.assertEqual(log["user_archived"], 1)

    def test_checkpoint_rejects_non_user_or_invalid_confirmation(self):
        from miniagent.user_history import check_user_history
        self.raw.extend([dict(role="user", content="q"), dict(role="assistant", content="a")])
        data = dict(context_refs=[[1, None], [2, None]])
        for extra in (dict(user_states={"2": "resolved"}), dict(user_states={"1": "bad"}),
                      dict(user_resolved_last=[1]), dict(compact_round=-1)):
            with self.assertRaises(ValueError):
                check_user_history(data | extra, self.raw)

    def test_pressure_levels_and_long_session(self):
        from miniagent.user_history import UserHistory
        self.raw.append(dict(role="user", content="持续约束"))
        for n, level in [(4000, 0), (4001, 1), (8000, 1), (8001, 2), (12000, 2), (12001, 3)]:
            self.assertEqual(UserHistory(self.session, {1: n}, self.agent.compaction_budgets).pressure, level)
        for n in range(30):
            self.raw.append(dict(role="user", content="问题" + str(n)))
            old = list(self.session.active_refs())[1:-1]
            self.reply(states={"persistent": [1], "resolved": old},
                       users=[dict(id=i, ranges=[]) for i in old])
            self.agent.compact(True)
            self.assertEqual(self.session.active_refs()[1], None)
            self.assertLessEqual(len(self.session.active_refs()), 6)
        self.assertEqual(self.client.complete.call_count, 30)
        self.assertEqual(self.session.data["compact_round"], 30)
        self.assertEqual(len(self.raw), 31)

    def test_budget_and_atomicity(self):
        self.raw.append(dict(role="user",content="x"*80000))
        self.reply(summary="x"*4000)
        self.agent.compact(True)
        self.assertFalse(self.session.data["context_failure"])
        self.reply(summary="x"*6001)
        self.agent.compact(True)
        self.assertTrue(self.session.data["context_failure"])
        self.raw.append(dict(role="user",content="x"*80000))
        before = copy.deepcopy(self.session.data)
        self.client.complete.side_effect = TimeoutError()
        with self.assertRaises(ValueError):
            self.agent.compact(True)
        self.assertEqual(self.session.data,before)

    def test_read_archived_message_after_compaction(self):
        from miniagent.tools import ToolRegistry
        self.raw.append(dict(role="user", content="raw evidence"))
        tools = ToolRegistry(self.session.workspace, Mock(), Mock(), self.session.redact)
        tools.bind_session(self.session)
        tools._check_cancelled = Mock()
        result = tools.execute("read_history", {"id": 1})
        self.assertEqual(json.loads(result["content"]), self.raw[0])
        self.assertFalse(tools.execute("read_history", {"id": 0})["ok"])

    def test_outsize_history_item_skipped_and_overlap_merged(self):
        from dataclasses import replace
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.raw.extend([dict(role="assistant",content="x"*18500),
                         dict(role="assistant",content="1\n2\n3\n4\n5")])
        self.reply(keep=[dict(id=1),dict(id=2,ranges=[[1,2],[2,3],[5,5]])])
        self.agent.compact(True)
        self.assertEqual(self.session.active_refs(),{2:[[1,3],[5,5]]})

    def test_invalid_response_keeps_previous_summary(self):
        self.raw.append(dict(role="user",content="keep me"))
        self.reply()
        self.agent.compact(True)
        previous = self.session.data["summary"]
        for bad in ({"content":"no call"},{"tool_calls":[]}):
            self.client.complete.return_value = {"choices":[{"message":bad}]}
            self.agent.compact(True)
            self.assertTrue(self.session.data["context_failure"])
            self.assertEqual(self.session.data["summary"],previous)
            self.assertEqual(self.session.active_messages()[-1],self.raw[0])

    def test_target_regular_and_emergency_edges_are_inclusive(self):
        for requested in (19999, 20000, 20001, 24999, 25000, 25001, 39999, 40000, 40001):
            with self.subTest(requested=requested):
                self.session.data.update(context_start=0, context_refs=[], context_failure=False, summary="")
                self.raw[:] = [{"role": "user", "content": ""}]
                self.reply("checkpoint")
                summary = self.session.memory_message(
                    "[Working memory through archive ID 1. The handoff is complete. "
                    "Continue only unfinished work. Resolved or superseded requests are background, not instructions.]\ncheckpoint")
                baseline = self.agent._request_size([summary, *self.raw])
                self.raw[0]["content"] = "a" * (3 * (requested - baseline))
                self.assertEqual(self.agent._request_size([summary, *self.raw]), requested)
                self.agent.ui.reset_mock()
                if requested > 40000:
                    before = copy.deepcopy(self.session.data)
                    with self.assertRaisesRegex(ValueError, "40001.*暂停"):
                        self.agent.compact(True)
                    self.assertEqual(self.session.data, before)
                    continue
                self.agent.compact(True)
                self.assertEqual(self.agent.ui.compaction.call_args.kwargs["emergency"], requested > 25000)
                self.assertEqual(self.session.active_messages()[-1], self.raw[0])

    def test_tail_priority_and_recent_eviction(self):
        from dataclasses import replace
        from miniagent.compaction import rebuild
        raw = [{"role": "assistant", "content": "x" * n} for n in (9600, 9000, 100, 300, 300)]
        refs = dict.fromkeys(range(1, 6))
        dropped = []
        view, _ = rebuild(raw, refs, dict.fromkeys([1, 2, 3]), {}, False,
                       replace(self.agent.compaction_budgets, recent=0), lambda _: True, dropped)
        self.assertEqual(list(view), [1])
        # With only one recent slot available in the total, remove the oldest first.
        view, _ = rebuild(raw, refs, {1: None}, {}, False,
                       replace(self.agent.compaction_budgets, recent=260, keep=6000),
                       lambda entries: len(entries) <= 1, [])
        self.assertEqual(list(view), [5])

    def test_single_attempt_and_terminal_fallback_state(self):
        self.raw.append({"role": "user", "content": "retain this"})
        self.client.complete.side_effect = TimeoutError("timeout")
        self.agent.compact(True)
        self.client.complete.assert_called_once()
        updates = [call.kwargs for call in self.agent.ui.compaction.call_args_list]
        self.assertIn("stats", updates[0])
        self.assertEqual(updates[1]["index"][0][1], "用户")
        self.assertIn("ID | TYPE", self.client.complete.call_args.args[0][-1]["content"])
        self.assertEqual(updates[2]["fallback"], "timeout")
        self.assertTrue(self.session.data["context_failure"])
        self.assertEqual(self.session.active_messages()[-1], self.raw[0])

    def test_large_latest_tool_receipt_precedes_new_work_after_reload(self):
        self.raw.extend([{"role": "user", "content": "run diagnose once"},
                         {"role": "assistant", "content": None, "tool_calls": [
                             {"type": "function", "id": "cmd", "function": {
                                 "name": "run_command", "arguments": '{"command":"diagnose"}'}}]},
                         {"role": "tool", "tool_call_id": "cmd", "content": json.dumps(
                             {"ok": False, "exit_code": 1, "output": "log" * 12000})}])
        self.reply()
        self.agent.compact(True)
        self.assertEqual(self.session.active_messages()[1], self.raw[0])
        receipt = self.session.active_messages()[-1]["content"]
        for token in ("archive ID 3", "diagnose", '"exit_code": 1'):
            self.assertIn(token, receipt)
        self.session.append({"role": "user", "content": "follow-up"})
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_messages()[-2]["content"], receipt)
        self.assertEqual(restored.active_messages()[-1]["content"], "follow-up")
        self.assertEqual(restored.messages[2], self.raw[2])

    def test_full_decision_trace_reopens_at_original_boundary(self):
        from miniagent.ui import Terminal
        from miniagent.compact_display import CompactRecord
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.raw.append(dict(role="user", content="request"))
        self.command("compiler output", debug="local metadata")
        self.reply("original summary", keep=[1, 99, dict(id=3, ranges=[[0, 2]]), "unsafe payload"],
                   users=[dict(id=1, ranges=[])])
        first = self.client.complete.return_value
        self.reply("unused", keep=[3, 3])
        self.client.complete.side_effect = [first, self.client.complete.return_value]
        self.agent.compact(True)
        report, = ui.events
        ui.toggle_record(report)
        shown = "".join(t for _, t in ui.fragments(width=130))
        for label in ("首次建议保留 4 项", "无效 4 项", "纠正", "用户保护已保留", "编号无效",
                      "0–2 行", "行号范围无效", "选择格式无效", "重复编号", "裁剪", "近期已覆盖 1 条"):
            self.assertIn(label, shown)
        self.assertLess(shown.index("模型建议"), shown.index("上下文摘要"))
        self.assertNotIn("unsafe payload", shown)
        saved = json.dumps(self.session.data["compact_reports"])
        for text in ("compiler output", "local metadata", "unsafe payload", "unused"):
            self.assertNotIn(text, saved)
        self.session.append(dict(role="user", content="next task"))
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_messages(), self.session.active_messages())
        self.assertNotIn("keep_items", str(restored.active_messages()))
        ui.restore(restored.messages, restored.data)
        previous = ui.events[-2]
        self.assertIsInstance(previous, CompactRecord)
        self.assertFalse(previous.expanded)
        self.assertEqual(previous._choice_rows(), report._choice_rows())
        ui.toggle_record(previous)
        ui.fragments()
        ui.toggle_record(previous.messages[3])
        text = "".join(t for _, t in ui.fragments())
        self.assertIn("收起 #3", text)
        self.assertNotIn("local metadata", text)
        self.assertEqual(self.client.complete.call_count, 2)

    def test_repeated_reports_restore_only_then_visible_lines_and_fallback(self):
        from dataclasses import replace
        from miniagent.compact_display import restore_reports
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.command("hidden first\nvisible\nhidden last")
        self.reply("first", keep=[dict(id=2, ranges=[[2, 2]])])
        self.agent.compact(True)
        self.reply("second", keep=[2])
        self.agent.compact(True)
        self.client.complete.side_effect = TimeoutError("private failure")
        self.agent.compact(True)
        records = self.session.data["compact_reports"]
        self.assertNotIn("private failure", str(records))
        records.insert(1, {"boundary": 12345})
        reports = restore_reports(self.session.data, str)[2]
        self.assertEqual([r.memory for r in reports], ["first", "second", ""])
        self.assertIn("hidden first", reports[0].archive_detail(2))
        self.assertIn("visible", reports[1].archive_detail(2))
        self.assertNotIn("hidden", reports[1].archive_detail(2))
        self.assertEqual(reports[2].fallback, "TimeoutError")

    def test_all_rejected_choices_still_have_a_panel(self):
        from miniagent.compact_display import restore_reports
        self.raw.append(dict(role="user", content="protected"))
        self.reply(keep=[1, 77])
        self.agent.compact(True)
        report, = restore_reports(self.session.data, str)[1]
        text = "".join(t for _, t in report.fragments(True, 100))
        for label in ("原文选择降级", "未请求纠正", "模型建议 · 共 2 项 · 采纳 0 条",
                      "用户保护已保留", "编号无效", "77"):
            self.assertIn(label, text)

    def test_live_report_expands_then_folds_and_keeps_details(self):
        from miniagent.ui import Terminal
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.raw.append({'role': 'assistant', 'content': 'line one | more\nline two'})
        self.reply('remember this', keep=[{'id': 1, 'ranges': [[1, 2]]}])
        response = self.client.complete.return_value
        response['usage'] = {'prompt_tokens': 6083, 'completion_tokens': 1237}

        def shown():
            return ''.join(text for _, text in ui.fragments())

        def complete(*args, **kwargs):
            self.assertIn('正在生成摘要', shown())
            self.assertIn('line one | more', shown())
            ui.toggle_record(ui.events[0])
            self.assertNotIn('消息索引', shown())
            ui.toggle_record(ui.events[0])
            return response

        self.client.complete.side_effect = complete
        self.agent.compact(True)
        report, = ui.events
        self.assertIn('上下文已压缩', shown())
        self.assertNotIn('消息索引', shown())
        self.assertEqual(shown().count('压缩请求用量'), 1)
        ui.toggle_record(report)
        self.assertIn('内容预览', shown())
        self.assertIn('处理结果', shown())
        self.assertIn('手动压缩', shown())
        self.assertLess(shown().index('remember this'), shown().index('消息索引'))
        ui.toggle_record(report.sections['index'])
        self.assertNotIn('内容预览', shown())
        self.assertIn('处理结果', shown())
        ui.toggle_record(report)
        ui.toggle_record(report)
        self.assertIn('内容预览', shown())
        self.assertNotIn('第 1–2 行', shown())
        for label in ('手动压缩', '消息索引', '全文保留', '压缩请求用量', '6,083', '1,237', 'remember this'):
            self.assertIn(label, shown())
        self.assertNotIn('本次请求用量', shown())
        ui.toggle_details()
        ui.toggle_details()
        self.assertIn('remember this', shown())
        ui.toggle_record(report)
        self.assertNotIn('remember this', shown())
        self.client.complete.assert_called_once()

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
    def test_index_previews_toggle_visible_content_independently(self):
        from miniagent.ui import Terminal
        from miniagent.terminal_layout import fold_rows
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.raw.append(dict(role="assistant", content="a"*200 + "middle secret-value " + "z"*200,
                             reasoning_content="private-reasoning"))
        self.session.redact.add("secret-value")
        self.command("command-output", debug="local-only")
        self.reply()
        self.agent.compact(True)
        report, = ui.events
        ui.toggle_record(report)

        def screen():
            return "".join(t for _, t in ui.fragments(width=24))

        self.assertNotIn("middle", screen())
        first = report.messages[1]
        ui.toggle_record(first)
        self.assertIn("middle [REDACTED]", screen())
        for token in ("private-reasoning", "secret-value", "local-only"):
            self.assertNotIn(token, screen())
        targets = fold_rows(ui.fragments(width=24), ui._fold_targets)
        self.assertTrue(any(r.event is first and r.clickable and y > r.heading
                            for y, r in targets.items() if y < r.heading + first.summary_rows))
        ui.toggle_record(report.messages[3])
        self.assertIn("middle", screen())
        self.assertIn("command-output", screen())
        self.assertNotIn("local-only", screen())
        ui.toggle_details()
        ui.toggle_record(first)
        self.assertNotIn("middle", screen())
        self.assertTrue(report.messages[3].expanded)
        self.client.complete.assert_called_once()

    def test_plain_terminal_displays_model_strategy(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from miniagent.ui import Terminal
        self.raw.append({"role": "assistant", "content": "old analysis"})
        self.raw.append({"role": "user", "content": "request"})
        self.reply("handoff text", keep=[{"id": 1}], states={"resolved": [2]})
        self.agent.ui = Terminal(self.session.redact, plain=True)
        self.agent.ui.detailed = True
        output = StringIO()
        with redirect_stdout(output):
            self.agent.compact(True)
        text = output.getvalue()
        for token in ("消息索引", "模型", "正在生成摘要", "handoff text", "保留原文",
                      "用户·已解决", "用户原文目标", "累计成功 1 次", "手动压缩", "已保留 · 近期消息", "上下文已就绪"):
            self.assertIn(token, text)
        args, kwargs = self.client.complete.call_args
        self.assertEqual([t["function"]["name"] for t in kwargs["tools"]], ["compact_context"])
        self.assertEqual(kwargs["compaction_limit"], 5000)
        self.assertEqual(args[0][:-1], self.raw)
        self.assertNotIn("compact_context", str(self.agent.tools.schemas))

    def command(self, output, **options):
        call = dict(id="cmd", type="function", function=dict(name="run_command",
                    arguments=json.dumps({"command": "gcc --version"})))
        result = dict(ok=True, complete=True, job_id="abcd12345678", exit_code=0, output=output)
        result.update(options)
        self.raw.extend([dict(role="assistant", content=None, tool_calls=[call]),
                         dict(role="tool", tool_call_id="cmd", content=json.dumps(result))])

    def test_full_ranges_preserve_command_projection_and_call_pair(self):
        from dataclasses import replace
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.command("gcc 16.2")
        self.reply(keep=[dict(id=2, ranges=[[1, 1]])])
        self.agent.compact(True)
        request = self.client.complete.call_args.args[0]
        for token in ("gcc --version", "exit 0", "gcc 16.2"):
            self.assertIn(token, request[-1]["content"])
        self.assertNotIn("abcd12345678", str(request))
        self.assertNotIn("job_id", str(self.agent.request_messages()))
        self.assertIn("job_id", self.raw[1]["content"])
        self.assertEqual(self.session.active_refs(), {1: None, 2: None})
        self.assertEqual(self.agent.ui.compaction.call_args.kwargs["sources"], {1: "调用配对", 2: "模型选取"})

    def test_partial_tool_lines_roundtrip_and_stay_private(self):
        from dataclasses import replace
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.command("hidden first\nvisible\nhidden last")
        self.reply(keep=[dict(id=2, ranges=[[2, 2]])])
        self.agent.compact(True)
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_refs()[2], [[2, 2]])
        self.assertEqual(restored.active_messages(), self.session.active_messages())
        tool, body = next(parse_observation(m["content"]) for m in self.agent.request_messages() if m["role"] == "tool")
        self.assertNotIn("job_id", tool)
        self.assertEqual(body, "[lines 2-2]\nvisible\n")
        self.reply(keep=[dict(id=2, ranges=[[1, 3]])])
        self.agent.compact(True)
        self.assertNotIn("hidden", str(self.client.complete.call_args.args[0]))
        self.assertNotIn(2, self.session.active_refs())

    def test_legacy_json_range_restores_whole_output(self):
        self.command("first\nsecond")
        self.session.data.update(context_refs=[[1, None], [2, [[1, 1]]]], context_start=2)
        self.session.save()
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_refs(), {1: None, 2: None})
        self.assertEqual(restored.active_messages(), self.raw)

    def test_usable_jobs_remain_in_index(self):
        for options in ({"complete": False, "exit_code": None}, {"truncated": True}, {"has_more": True}):
            self.raw.clear()
            self.command("log", **options)
            index = history_index(self.raw, self.session.active_refs(), self.agent.compaction_budgets)
            self.assertIn("abcd12345678", index)
            self.assertNotIn("arguments", index)

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
    def test_retention_colors_and_actual_budget_outcome(self):
        from dataclasses import replace
        from miniagent.ui import Terminal
        from miniagent.terminal_layout import fold_rows
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0, keep=500)
        self.raw.append(dict(role="assistant", content="x" * 2000))
        self.command("bad input", ok=False, exit_code=1)
        self.reply(keep=[dict(id=3), dict(id=1)])
        self.agent.compact(True)
        report, = ui.events
        ui.toggle_record(report)
        targets = fold_rows(ui.fragments(), ui._fold_targets)
        for section in report.sections.values():
            self.assertTrue(any(row.event is section and row.clickable for row in targets.values()))
            self.assertTrue(section.expanded)
        fragments = ui.fragments(width=120)
        self.assertIn(("class:tool.success", "全文保留 · 调用配对"), fragments)
        self.assertIn(("class:tool.muted", "仅归档"), fragments)
        self.assertIn(("class:tool.muted", "未保留 · 超出预算"), fragments)
        text = "".join(value for _, value in fragments)
        self.assertIn("✗ exit 1 · bad input", text)
        self.assertNotIn("超出近期原文预算", text)
        self.assertIn("采纳 1 条", text)
        self.assertIn("仅归档", "".join(t for _, t in ui.fragments(width=24)))

    def test_file_previews_show_paths_ranges_counts_and_changes(self):
        from miniagent.compaction import excerpt
        from miniagent.history_preview import description
        cases = [
            ("read_file", {"path": "main.py", "offset": 8},
             {"path": "main.py", "content": "8: a\n9: b", "offset": 8, "total_lines": 10},
             "main.py", "第 8–9 行"),
            ("search_text", {"query": "hello", "path": "src"},
             {"matches": [{"text": "hello"}]}, "hello src", "1 处匹配"),
            ("apply_patch", {"patch": "*** Begin Patch\n*** Update File: main.py\n*** End Patch"},
             {"files": [{"path": "main.py"}], "diff": "--- a/main.py\n+++ b/main.py\n-old\n+new"},
             "main.py", "1 个文件 · +1 −1"),
        ]
        for name, args, result, call_text, result_text in cases:
            call = {"function": {"name": name, "arguments": json.dumps(args)}}
            self.assertIn(call_text, description({"tool_calls": [call]}, None))
            message = {"role": "tool", "content": json.dumps({"ok": True, **result})}
            self.assertIn(result_text, description(message, name))
            if name == "read_file":
                selected = excerpt(message, [[2, 2]])
                self.assertIn("9: b", description(selected, name))
                self.assertNotIn("8: a", selected["content"])

    def test_adjacent_ranges_cover_whole_body(self):
        from miniagent.compaction import validated
        self.raw.append({"role": "assistant", "content": "line one\nline two"})
        items = [{"id": 1, "ranges": [[2, 2], [1, 1]]}]
        self.assertEqual(validated(items, self.raw, {1: None}, False, 1000, []), {1: None})

    def test_stale_reads_joint_history_and_disk_mtime_deprioritization(self):
        from dataclasses import replace
        import os
        from miniagent.budget import model_observation, parse_observation
        from miniagent.compaction import CompactPlan, apply_plan, check_view
        from miniagent.stale_reads import stale_read_ids
        from miniagent.tools import ToolRegistry

        workspace = self.session.workspace
        edited = workspace / "edited.py"
        external = workspace / "external.py"
        paged = workspace / "paged.py"
        edited.write_text("\n".join(f"e{i} = {i}" for i in range(1, 25)) + "\n", encoding="utf-8")
        external.write_text("\n".join(f"x{i} = {i}" for i in range(1, 25)) + "\n", encoding="utf-8")
        paged.write_text("\n".join(f"p{i} = {i}" for i in range(1, 15)) + "\n", encoding="utf-8")
        tools = ToolRegistry(workspace, None, lambda *_: True, lambda s: s)

        r_edited = tools.execute("read_file", {"path": "edited.py"})
        r_external = tools.execute("read_file", {"path": "external.py"})
        r_page1 = tools.execute("read_file", {"path": "paged.py", "offset": 1, "limit": 5})
        r_page2 = tools.execute("read_file", {"path": "paged.py", "offset": 6, "limit": 5})
        r_page3 = tools.execute("read_file", {"path": "paged.py", "offset": 11, "limit": 5})
        r_page1_again = tools.execute("read_file", {"path": "paged.py", "offset": 1, "limit": 6})
        self.assertIsInstance(r_edited["mtime_ns"], int)
        # mtime_ns stays archive-only and is stripped from model observations.
        proj_meta, _ = parse_observation(model_observation(
            {"role": "tool", "tool_call_id": "r1", "content": json.dumps(r_edited)}, "read_file")["content"])
        self.assertNotIn("mtime_ns", proj_meta)

        edit_res = tools.execute("edit_file", {"path": "edited.py", "edits": [{"old_text": "e1 = 1", "new_text": "e1 = 99"}]})
        self.assertTrue(edit_res["ok"])
        # Simulate external edit (mtime changed on disk without any edit_file in history).
        external.write_text("externally modified\n", encoding="utf-8")
        bumped = r_external["mtime_ns"] + 2_000_000_000
        os.utime(external, ns=(bumped, bumped))

        def call_msg(cid, name, args):
            return {"role": "assistant", "content": None,
                    "tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}

        def tool_msg(cid, payload):
            return {"role": "tool", "tool_call_id": cid, "content": json.dumps(payload)}

        raw = [
            {"role": "user", "content": "fix files"},
            {"role": "assistant", "content": "important fresh analysis"},
            call_msg("r_ed", "read_file", {"path": "edited.py"}), tool_msg("r_ed", r_edited),
            call_msg("r_ex", "read_file", {"path": "external.py"}), tool_msg("r_ex", r_external),
            call_msg("r_p1", "read_file", {"path": "paged.py", "offset": 1, "limit": 5}), tool_msg("r_p1", r_page1),
            call_msg("r_p2", "read_file", {"path": "paged.py", "offset": 6, "limit": 5}), tool_msg("r_p2", r_page2),
            call_msg("r_p1b", "read_file", {"path": "paged.py", "offset": 1, "limit": 6}), tool_msg("r_p1b", r_page1_again),
            call_msg("ed", "edit_file", {"path": "edited.py"}), tool_msg("ed", edit_res),
            # Mixed group: one stale read + one fresh read in parallel.
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "mix_s", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"external.py"}'}},
                {"id": "mix_f", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"paged.py","offset":11,"limit":5}'}},
            ]},
            tool_msg("mix_s", r_external),
            tool_msg("mix_f", r_page3),
        ]
        refs = {i: None for i in range(1, len(raw) + 1)}
        stale = stale_read_ids(raw, refs, workspace)
        # IDs: 4=r_ed (edited), 6=r_ex (disk mtime), 8=r_p1 (superseded by r_p1b), 16=mix_s (disk mtime)
        # Fresh: 10=r_p2 (disjoint range), 12=r_p1b (latest), 17=mix_f (fresh)
        self.assertEqual(stale, {4, 6, 8, 16})

        index = history_index(raw, refs, self.agent.compaction_budgets, stale=stale)
        self.assertIn("4 | T |", index)
        self.assertIn("read_file [stale]", index)

        dropped = []
        budgets = replace(self.agent.compaction_budgets, recent=1200)
        view, _ = apply_plan(raw, refs, CompactPlan({}, {}, False, budgets, frozenset(stale)), lambda _: True, dropped)
        # Pure stale read groups (3-4, 5-6, 7-8) are skipped from automatic recent; fresh analysis (2) is retained.
        self.assertNotIn(4, view)
        self.assertNotIn(6, view)
        self.assertNotIn(8, view)
        self.assertIn(2, view)
        # Mixed group keeps pairing valid and trims stale read (16) to a 1-line stub.
        self.assertEqual(view[16], [[1, 1]])
        self.assertIsNone(view[17])
        check_view(raw, list(view.items()), len(raw))
        # Explicit model keep still overrides automatic de-prioritization when requested.
        kept_view, _ = apply_plan(raw, refs, CompactPlan({4: None}, {}, False, budgets, frozenset(stale)), lambda _: True, [])
        self.assertIn(4, kept_view)
        check_view(raw, list(kept_view.items()), len(raw))
