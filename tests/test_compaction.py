import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from types import SimpleNamespace

from miniagent.core import Agent
from miniagent.compaction import history_index
from miniagent.sessions import Session, validate_and_repair
from miniagent.budget import estimate_tokens


class CompressionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.session = Session(Path(directory.name), "deepseek", "test")
        self.addCleanup(self.session.close)
        self.client = Mock(config=SimpleNamespace(max_tokens=5000))
        self.agent = Agent(self.client, self.session, SimpleNamespace(schemas=[]), [], Mock())
        self.raw = self.session.messages

    def reply(self, summary="known facts", keep=(), users=()):
        args = json.dumps(dict(summary=summary, keep=keep, compress_users=users))
        self.client.complete.return_value = {"choices": [{"message": {"tool_calls": [
            {"function": {"name": "compact_context", "arguments": args}}]}}]}

    def test_long_task_roundtrip(self):
        for text in ("short instruction", "a" * 9000, "x"*30000+"\nconstraint\n"+"y"*30000+"\nend"):
            self.raw.append(dict(role="user", content=text))
        self.raw.append(dict(role="assistant", content="design\nwrong\nreason"))
        for i in range(100):
            call = dict(id=str(i), type="function", function=dict(name="test", arguments="{}"))
            self.raw.extend([dict(role="assistant", content=None, tool_calls=[call]),
                             dict(role="tool", tool_call_id=str(i), content="early fact\n"+"x"*256)])
        archive = copy.deepcopy(self.raw)
        prefix = self.agent.request_messages()
        self.reply(keep=[dict(id=4,ranges=[[1,1],[3,3]]),dict(id=6,ranges=[[1,1]])],
                   users=[dict(id=3,ranges=[[2,2],[4,4]])])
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
        self.reply("new facts")
        self.agent.compact(True)
        self.assertEqual(prefix,self.client.complete.call_args.args[0][:-1])
        self.assertEqual(self.session.active_refs()[3],[[2,2],[4,4]])
        self.assertNotIn("known facts",str(self.session.active_messages()))
        restored = Session(self.session.workspace,"deepseek","test",save=False).load(self.session.data['id'])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_messages(),self.session.active_messages())

    def test_bad_ranges_and_duplicates_protect_user(self):
        self.raw.append(dict(role="user",content="x"*3200))
        for users in ([dict(id=1,ranges=[[0,2]])], [dict(id=1,ranges=[])]*2,
                      [dict(id=9,ranges=[])]):
            self.reply(users=users)
            self.agent.compact(True)
            self.assertEqual(self.session.active_messages()[-1],self.raw[0])

    def test_budget_and_atomicity(self):
        self.raw.append(dict(role="user",content="x"*80000))
        self.reply(summary="x"*12000)
        self.agent.compact(True)
        self.assertFalse(self.session.data["context_failure"])
        self.reply(summary="x"*12001)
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
        for bad in ({"content":"no call"},{"tool_calls":[]},{"tool_calls":[{"function":{
                "name":"compact_context","arguments":'{"summary":"missing arrays"}'}}]}):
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
                    "Continue the original user task.]\ncheckpoint")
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
        view = rebuild(raw, refs, dict.fromkeys([1, 2, 3]), {}, 0,
                       self.agent.compaction_budgets, lambda _: True, dropped)
        self.assertEqual(list(view), [1])
        # With only one recent slot available in the total, remove the oldest first.
        view = rebuild(raw, refs, {1: None}, {}, 260,
                       replace(self.agent.compaction_budgets, keep=6000),
                       lambda entries: len(entries) <= 1, [])
        self.assertEqual(list(view), [5])

    def test_single_attempt_and_terminal_fallback_state(self):
        self.raw.append({"role": "user", "content": "retain this"})
        self.client.complete.side_effect = TimeoutError("timeout")
        self.agent.compact(True)
        self.client.complete.assert_called_once()
        updates = [call.kwargs for call in self.agent.ui.compaction.call_args_list]
        self.assertIn("stats", updates[0])
        self.assertIn("ID | TYPE", updates[1]["index"])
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
        for label in ('手动压缩', '消息索引', '第 1–2 行', '压缩请求用量', '6,083', '1,237', 'remember this'):
            self.assertIn(label, shown())
        self.assertNotIn('本次请求用量', shown())
        ui.toggle_details()
        ui.toggle_details()
        self.assertIn('remember this', shown())
        ui.toggle_record(report)
        self.assertNotIn('remember this', shown())
        self.client.complete.assert_called_once()

    def test_plain_terminal_displays_model_strategy(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from miniagent.ui import Terminal
        self.raw.append({"role": "assistant", "content": "old analysis"})
        self.reply("handoff text", keep=[{"id": 1}])
        self.agent.ui = Terminal(self.session.redact, plain=True)
        self.agent.ui.detailed = True
        output = StringIO()
        with redirect_stdout(output):
            self.agent.compact(True)
        text = output.getvalue()
        for token in ("消息索引", "模型", "正在生成摘要", "handoff text", "保留原文",
                      "手动压缩", "沿用当前原文", "上下文已就绪"):
            self.assertIn(token, text)
        args, kwargs = self.client.complete.call_args
        self.assertEqual([t["function"]["name"] for t in kwargs["tools"]], ["compact_context"])
        self.assertEqual(kwargs["compaction_limit"], 5000)
        self.assertEqual(args[0][:-1], self.raw)
        self.assertNotIn("compact_context", str(self.agent.tools.schemas))
