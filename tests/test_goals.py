"""Goals use a private decision, never a terminal tool call."""
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

from miniagent import goal_commands, goals
from miniagent.api import APIError
from miniagent.core import Agent
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session, read_checkpoint, validate_and_repair
from miniagent.tools import ToolRegistry
from miniagent.ui import Terminal
from tests.storage_case import StorageCase
from tests.test_core import ScriptedClient, call, completion


def review(status="complete", reason="Tests passed"):
    return completion(json.dumps(dict(status=status, reason=reason), ensure_ascii=False))


def tools(*calls):
    return completion(None, list(calls))


def metered(response):
    response["usage"] = {"input_tokens": 10, "output_tokens": 4,
                         "input_tokens_details": {"cached_tokens": 8}}
    return response


class GoalTests(StorageCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.redact = Redactor("test-secret-key")
        self.ui = Terminal(self.redact, plain=True)
        self.ui._write = Mock()
        self.manager = ProcessManager(self.root, self.ui.approve, self.redact)
        self.addCleanup(self.manager.close)
        self.tools = ToolRegistry(self.root, self.manager, self.ui.approve, self.redact, lambda: "trust")
        self.session = self.new()

    def new(self):
        session = Session(self.root, "openai", "fake", redact=self.redact)
        self.addCleanup(session.close)
        return session

    def agent(self, *results, **kwargs):
        return Agent(ScriptedClient(results), self.session, self.tools, [], self.ui, **kwargs)

    def test_private_review_continues_then_accepts_only_the_work_answer(self):
        agent = self.agent(completion("premature"), review("continue", "缺少测试 test-secret-key"),
                           tools(call("read", "{}", "list_directory")), completion("verified"),
                           review(reason="已核对结果"), completion("normal"))
        self.assertTrue(goals.pursue(agent, "检查"))
        requests = agent.client.requests
        self.assertEqual([bool(r["tools"]) for r in requests], [True, False, True, True, False])
        self.assertNotIn("update_goal", str(requests))
        self.assertEqual(requests[1]["messages"][:-2], requests[0]["messages"])
        self.assertEqual(requests[1]["messages"][-2]["content"], "premature")
        self.assertIn(goals.REVIEW, requests[1]["messages"][-1]["content"])
        for criterion in ('last relevant edit', 'actual user path', 'cross-module', 'failure cases'):
            self.assertIn(criterion, goals.REVIEW)
        self.assertNotIn(goals.REVIEW, str(requests[2]))
        self.assertTrue(self.session.messages[1]["completion_deferred"])
        self.assertIn("缺少测试", requests[2]["messages"][-1]["content"])
        self.assertEqual(self.session.messages[-1]["content"], "verified")
        output = "".join(t for _, t in self.ui.fragments())
        self.assertIn("目标复核 · 继续：缺少测试", output)
        self.assertIn("目标复核 · 已完成：已核对结果", output)
        for hidden in ("premature", "test-secret-key", goals.REVIEW, '"status":'):
            self.assertNotIn(hidden, output)
        self.assertNotIn("test-secret-key", str(self.session.messages))
        self.assertTrue(agent.run("another task"))
        self.assertEqual(len(requests), 6)
        self.assertNotIn(goals.REVIEW, str(requests[-1]))
        self.assertEqual(self.session.messages, validate_and_repair(self.session.messages))

    def test_continue_is_not_a_stall_even_after_many_identical_drafts(self):
        drafts = [reply for _ in range(12) for reply in (completion('premature'), review('continue'))]
        agent = self.agent(*drafts, completion('ready'), review())
        self.assertTrue(goals.pursue(agent, 'inspect'))
        self.assertEqual(len(agent.client.requests), 26)
        goal = read_checkpoint(self.session.path)['goal']
        self.assertEqual((goal['status'], goal['reviews'], goal['continues']), ('complete', 13, 12))
        self.assertEqual(sum(bool(m.get('completion_deferred')) for m in self.session.messages), 12)
        self.assertNotIn('premature', str(self.ui.fragments()))
        self.assertEqual(self.session.messages[-1]['content'], 'ready')

    def test_continue_resets_guard_but_repeated_plans_are_still_bounded(self):
        self.tools.update_plan_enabled = True
        def plan(cid):
            return tools(call(cid, '{"plan":[{"step":"review","status":"in_progress"}]}', "update_plan"))
        agent = self.agent(plan('first'), completion('draft'), review('continue'),
                           plan('second'), plan('third'), plan('fourth'))
        self.assertFalse(goals.pursue(agent, "inspect"))
        self.assertEqual(len(agent.client.requests), 6)
        self.assertEqual(self.session.data['status'], 'stalled')
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        self.assertTrue(goals.pursue(self.agent(completion(), review()), None))
        self.assertEqual(self.session.data['goal']['reviews'], 2)

    def test_goal_timer_survives_detour_reload_and_resume_without_counting_idle_time(self):
        now = [100.0]
        with patch('miniagent.goals.monotonic', side_effect=lambda: now[0]):
            def advance(*args):
                now[0] += 11.25
            self.ui.begin_request = advance
            self.assertFalse(goals.pursue(self.agent(completion(), review('continue'), max_rounds=1), '9小时'))
            self.assertEqual(goals.progress(self.session), ('paused', 11, '9小时'))
            now[0] += 100000
            self.assertTrue(self.agent(completion()).run('detour'))
            self.session.close()
            self.session = self.new().load('latest')
            self.assertEqual(goals.progress(self.session), ('paused', 11, '9小时'))
            self.assertTrue(goals.pursue(self.agent(completion(), review()), None))
            now[0] += 300
            goal = read_checkpoint(self.session.path)['goal']
            self.assertEqual((goal['elapsed_ms'], goal['reviews'], goal['continues']), (22500, 2, 1))
            self.assertEqual(goals.progress(self.session), ('complete', 22, '9小时'))
            self.assertIn('复核 2 次 · 继续 1 次', goal_commands.panel(Mock(session=self.session, ui=self.ui)).text())

    def test_invalid_review_or_tool_request_pauses_without_dispatch(self):
        agent = self.agent(completion(), tools(call("x", '{"path":"bad","content":"x"}', "write_file")))
        self.assertFalse(goals.pursue(agent, "inspect"))
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        self.assertFalse((self.root / "bad").exists())
        self.assertTrue(self.session.messages[-1]["completion_deferred"])
        for text in ('yes', '[]', '{"status":"complete"}', '{"status":"bad","reason":"test"}',
                     '{"status":"blocked","status":"complete","reason":"a"}',
                     '{"status":"complete","reason":" "}', '{"status":"complete","reason":false}',
                     json.dumps(dict(status="complete", reason="\ud800")),
                     json.dumps(dict(status="complete", reason="r" * 301))):
            with self.subTest(text=text), self.assertRaises(goals.GoalPause):
                goals.decision(text)
        self.assertFalse(goals.pursue(self.agent(completion(), completion("yes")), None))

    def test_review_counts_usage_but_not_work_rounds(self):
        agent = self.agent(metered(completion()), metered(review()), max_rounds=1)
        self.assertTrue(goals.pursue(agent, "inspect"))
        self.assertEqual(self.session.data["goal"]["used"], 28)
        self.assertEqual(self.session.data["active_turn"]["rounds"], 1)
        self.assertEqual(self.session.data["turn_usage"]["0"]["requests"], 2)
        self.assertNotIn("Remaining this run", str(agent.client.requests))
        self.assertNotIn("Remaining this run", str(self.session.messages))

    def test_pending_input_invalidates_completion_even_at_round_limit(self):
        agent = self.agent(completion(), review(reason="stale verdict"), max_rounds=1)
        self.ui.has_pending_inputs = lambda: len(agent.client.requests) == 2
        self.assertFalse(goals.pursue(agent, "inspect"))
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        self.assertTrue(any(m.get("completion_deferred") for m in self.session.messages))
        self.assertNotIn("stale verdict", str(self.session.data))
        self.assertNotIn("stale verdict", str(self.ui.fragments()))

    def test_followup_during_review_requires_a_new_answer_and_verdict(self):
        agent = self.agent(completion("old draft"), review(reason="outdated"),
                           completion("new answer"), review(reason="rechecked"))
        self.ui.has_pending_inputs = lambda: len(agent.client.requests) == 2
        self.ui.take_ready_pending_inputs = lambda: ["also check Windows"] if self.ui.has_pending_inputs() else []
        self.assertTrue(goals.pursue(agent, "inspect"))
        self.assertEqual(agent.client.requests[2]["messages"][-1]["content"], "also check Windows")
        self.assertEqual(self.session.data["goal"]["evidence"], "rechecked")
        self.assertEqual(self.session.messages[-1]["content"], "new answer")
        self.assertNotIn("outdated", str(agent.client.requests) + str(self.ui.fragments()))

    def test_parked_jobs_follow_the_original_goal_across_an_intervening_task(self):
        first = self.agent(tools(call("r", "{}", "list_directory")), max_rounds=1)
        self.assertFalse(goals.pursue(first, "inspect"))
        self.session.data["active_turn"]["jobs"] = ["old_job"]
        second = self.agent(completion("different task"))
        self.assertTrue(second.run("unrelated question"))
        self.assertTrue(goals.continuing(second))
        self.session.data["status"] = "interrupted"
        self.session.data["active_turn"]["jobs"] = ["other_job"]
        self.assertFalse(goals.continuing(second))
        resumed = self.agent(completion(), review())
        self.assertTrue(goals.pursue(resumed, None))
        self.assertEqual(self.session.data["active_turn"]["start"], 0)
        self.assertEqual(self.session.data["paused_turns"][0]["jobs"], ["other_job"])
        observation = resumed.client.requests[0]["messages"][-1]
        self.assertEqual(json.loads(observation["content"])["error_code"], "UNKNOWN_JOB")
        self.assertEqual(self.session.messages, validate_and_repair(self.session.messages))

    def test_invalid_attachment_does_not_leave_an_unloadable_goal(self):
        self.agent(completion()).run("ordinary")
        with patch("miniagent.core.images.require_media", side_effect=ValueError("unreadable")):
            with self.assertRaisesRegex(ValueError, "unreadable"):
                goals.pursue(self.agent(), "inspect", attachments=[object()])
        self.assertNotIn("goal", self.session.data)
        self.session.close()
        self.assertNotIn("goal", self.new().load("latest").data)

    def test_blocked_answer_and_reason_are_visible_and_resumable(self):
        agent = self.agent(completion("Please supply data"), review("blocked", "Need sample data"))
        self.assertFalse(goals.pursue(agent, "inspect"))
        self.assertEqual(self.session.data["goal"]["status"], "blocked")
        self.assertIn("目标复核 · 受阻：Need sample data", "".join(t for _, t in self.ui.fragments()))
        app = Mock(session=self.session, ui=self.ui)
        self.assertIn("Need sample data", goal_commands.panel(app).text())
        self.assertTrue(goals.pursue(self.agent(completion(), review()), None))

    def test_retired_tool_is_unknown_and_not_required_by_profiles(self):
        self.assertEqual(self.tools.execute("update_goal", {})["error_code"], "UNKNOWN_TOOL")
        self.tools.profile = {"tools": ["read_file"]}
        self.tools.permission_mode = lambda: "read-only"
        agent = self.agent(completion(), review())
        self.assertTrue(goals.pursue(agent, "inspect"))
        self.assertNotIn("run_command", str(agent.client.requests[0]["tools"]))

    def test_required_job_prevents_even_requesting_a_review(self):
        agent = self.agent(completion(), max_rounds=1)
        with patch.object(agent, "_completion_blockers", return_value=[{"job_id": "pending"}]):
            self.assertFalse(goals.pursue(agent, "inspect"))
        self.assertEqual(len(agent.client.requests), 1)
        self.assertTrue(self.session.messages[1]["completion_deferred"])

    def test_interrupted_review_restores_as_paused_and_requires_fresh_decision(self):
        agent = self.agent(completion("test-secret-key"), APIError("offline"))
        with self.assertRaises(APIError):
            goals.pursue(agent, "inspect test-secret-key")
        self.assertNotIn("test-secret-key", str(agent.client.requests[-1]))
        path = self.session.path
        self.session.close()
        self.assertNotIn("test-secret-key", path.read_text(encoding="utf-8"))
        self.session = self.new().load("latest")
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        self.assertTrue(self.session.messages[-1]["completion_deferred"])
        resumed = self.agent(completion("ready"), review())
        self.assertTrue(goals.pursue(resumed, None))
        self.assertEqual(len(resumed.client.requests), 2)
        self.assertEqual(sum(m["role"] == "tool" for m in self.session.messages), 0)

    def test_journal_recovers_active_checkpoint_as_paused(self):
        captured = []
        agent = self.agent(metered(tools(call("ls", "{}", "list_directory"))), max_rounds=1)
        self.ui.result = lambda *a, **kw: captured.append(read_checkpoint(self.session.path))
        self.assertFalse(goals.pursue(agent, "inspect"))
        data, = captured
        self.assertEqual(data["goal"]["used"], 14)
        goals.restore(data, live=True)
        self.assertEqual(data["goal"]["status"], "active")
        goals.restore(data, live=False)
        self.assertEqual(data["goal"]["status"], "paused")
        for field, value in (("status", []), ("objective", ""), ("start", -1), ("used", True),
                             ('elapsed_ms', -1), ('reviews', True), ('continues', '1')):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "goal"):
                goals.restore({**data, "goal": {**data["goal"], field: value}}, live=False)

    def test_legacy_goal_drops_constraints_on_explicit_resume(self):
        self.assertFalse(goals.pursue(self.agent(completion(), review("continue"), max_rounds=1), "inspect"))
        self.session.data["goal"].update(status="budget_limited", audit_from=0, tokens=1, until=2,
                                         check="echo legacy-command", passed=True)
        self.session.save()
        self.session.close()
        self.session = self.new().load("latest")
        resumed = self.agent(completion(), review())
        self.assertTrue(goals.pursue(resumed, None))
        self.assertIn("旧版限制和验收命令不再生效", str(self.ui.fragments()))
        self.assertNotIn("legacy-command", str(resumed.client.requests) + str(self.ui.fragments()))
        self.assertFalse(set(self.session.data["goal"]) & {"tokens", "until", "check", "passed", "audit_from"})

    def test_contract_survives_compaction_and_detour_without_escalation(self):
        first = self.agent(tools(call("r", "{}", "list_directory")), max_rounds=1)
        self.assertFalse(goals.pursue(first, "keep the original scope"))
        self.assertTrue(self.agent(completion()).run("unrelated question"))
        with self.assertRaisesRegex(ValueError, "已有"):
            goals.pursue(self.agent(), "replacement")
        self.session.data.update(summary="old memory", context_start=len(self.session.messages))
        resumed = self.agent(completion(), review())
        self.assertTrue(goals.pursue(resumed, None))
        for request in resumed.client.requests:
            messages = request["messages"]
            self.assertTrue(any(m["role"] == "user" and "keep the original scope" in m["content"] for m in messages))
            self.assertFalse(any(m["role"] == "system" and "keep the original scope" in m["content"] for m in messages))

    def test_goal_command_preserves_text_and_rejects_retired_options(self):
        text = 'verify "C:\\a b"\nrun checks'
        self.assertEqual(goal_commands.parse(text), text)
        self.assertIsNone(goal_commands.parse("resume"))
        self.assertEqual(goal_commands.parse("-- resume work"), "resume work")
        for value in ('--tokens 100 x', '--until 15:00 x', '--check "pwd" x', 'resume --tokens 50', '--'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                goal_commands.parse(value)
        app = Mock(session=self.session, ui=self.ui)
        with self.assertRaises(ValueError):
            goal_commands.running(app, "clear")
        with self.assertRaises(ValueError):
            goal_commands.command(app, "pause")
