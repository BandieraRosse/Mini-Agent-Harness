import copy
import json
from unittest.mock import Mock

from miniagent.compaction import history_index
from miniagent.sessions import Session, validate_and_repair
from miniagent.budget import estimate_tokens
from tests.compaction_case import CompactionCase


class CompressionTests(CompactionCase):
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
        self.assertEqual([r['requests'] for r in self.session.data['closed_windows']], [2])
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

    def test_window_boundary_rolls_back_on_save_failure(self):
        self.raw.append(dict(role='user', content='first'))
        self.reply()
        self.session.save = Mock(side_effect=OSError('checkpoint failed'))
        with self.assertRaisesRegex(OSError, 'checkpoint failed'):
            self.agent.compact(True)
        self.assertNotIn('closed_windows', self.session.data)
        self.assertEqual(self.session.data['current_window']['requests'], 1)

    def test_window_usage_commits_with_compaction_and_reloads_journal(self):
        from miniagent import window_usage
        from miniagent.panels import Panel
        self.session.append(dict(role='user', content='first'))
        self.session.record_usage(dict(input_tokens=150, output_tokens=30, prompt_cache_hit_tokens=100))
        self.reply()
        self.client.complete.return_value['usage'] = dict(input_tokens=100, output_tokens=10)
        self.assertTrue(self.agent.compact(True))
        self.assertEqual(window_usage.count(self.session.data), 1)
        self.assertEqual(self.session.data['closed_windows'][0]['requests'], 2)
        self.session.record_usage(dict(input_tokens=200, output_tokens=20))
        self.session.append(dict(role='assistant', content='done'))
        restored = Session(self.session.workspace, 'deepseek', 'test', save=False).load(self.session.data['id'])
        self.addCleanup(restored.close)
        panel = Panel('windows', str)
        window_usage.show(panel, restored.data)
        self.assertIn('#1  2  250  100+未知  40  未知  290', panel.text())
        self.assertIn('#2 当前  1  200  未知  20  未知  220', panel.text())
        with self.assertRaisesRegex(ValueError, 'window usage'):
            restored._check_usage(dict(restored.data, current_window={'requests': -1}), restored.messages)

    def test_auto_compaction_at_total_input_limit_before_request_budget(self):
        self.agent.fixed = [dict(role='system', content='fixed instructions')]
        self.raw.extend([dict(role='user', content='inspect'), dict(role='assistant', content='')])
        self.raw[-1]['content'] = '字' * (255999 - self.agent.context_usage()[0])
        self.assertEqual(self.agent.context_usage(), (255999, 256000))
        self.assertFalse(self.agent.compact())
        self.client.complete.assert_not_called()
        self.raw[-1]['content'] += '字'
        self.assertEqual(self.agent.context_usage(), (256000, 256000))
        self.reply()
        self.assertTrue(self.agent.compact())
        self.client.complete.assert_called_once()
        self.assertEqual(self.agent.ui.compaction.call_args.args[0].target, 20000)
        self.assertEqual(len(self.session.data['closed_windows']), 1)
        self.assertLess(self.agent.context_usage()[0], 256000)

    def test_display_limit_tracks_both_reserves_without_recounting_history(self):
        self.agent.context_tokens = 256000
        self.assertEqual(self.agent.context_usage()[1], 236000)
        self.client.config.max_tokens = 32768
        self.assertEqual(self.agent.context_usage()[1], 219136)
        self.agent.context_tokens = 300000
        self.client.config.max_tokens = 65536
        self.assertEqual(self.agent.context_usage()[1], 230368)
        self.agent.context_tokens = 512000
        self.assertEqual(self.agent.context_usage()[1], 256000)
        self.agent.context_chars = 10000
        self.assertEqual(self.agent.context_usage()[1], 512000)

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
        self.assertEqual(len(restored.data['closed_windows']), 2)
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
                    # The rejected result still consumed one request, without closing the window.
                    before['current_window'] = dict(requests=1, prompt_missing=True, completion_missing=True,
                                                    cached_missing=True, reasoning_missing=True)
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

    def test_oversized_pending_job_receipt_has_a_usable_handle_even_on_fallback(self):
        self.raw.append(dict(role='user', content='run checks once'))
        self.command('noise' * 9000, complete=False, exit_code=None, purpose='task')
        self.reply(summary='')
        self.agent.compact(True)
        self.assertTrue(self.session.data['context_failure'])
        receipt = self.agent.request_messages()[-1]['content']
        self.assertIn('"job_id": "abcd12345678"', receipt)
        self.assertIn('"complete": false', receipt)
        self.assertNotIn('noise', receipt)

    def test_receipt_does_not_echo_arbitrary_job_fields_or_finished_handles(self):
        from miniagent.compaction import tool_receipt
        for job_id, done in [('x' * 100, False), ('abcd12345678', True), (['abcd12345678'], False)]:
            self.raw.clear()
            self.command('text', complete=done, job_id=job_id)
            self.assertNotIn('job_id', tool_receipt(self.raw, 0))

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
