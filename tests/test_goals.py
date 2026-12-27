"""Session goals are opt-in, bounded and never replay historical actions."""

from datetime import datetime
import json
from pathlib import Path
import tempfile
import time
from unittest.mock import Mock, patch

from miniagent import goals
from miniagent.api import APIError
from miniagent.core import Agent
from miniagent.goal_commands import parse
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session, read_checkpoint, validate_and_repair
from miniagent.tools import ToolRegistry
from miniagent.ui import Terminal
from tests.storage_case import StorageCase
from tests.process_fixtures import python_commands
from tests.test_core import ScriptedClient, call, completion


def report(status="complete", evidence="Verified the output", cid="audit"):
    return call(cid, json.dumps({"status": status, "evidence": evidence}), "update_goal")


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

    def pursue(self, agent, prompt="inspect", **kwargs):
        return goals.pursue(agent, prompt, goals.Options(**kwargs))

    def test_requires_evidence_before_validated_final_and_normal_task_is_unchanged(self):
        agent = self.agent(completion("premature"), tools(report()), completion("verified"), completion("normal"))
        self.assertTrue(self.pursue(agent))
        self.assertIn("update_goal", str(agent.client.requests[0]["tools"]))
        self.assertTrue(self.session.messages[1]["completion_deferred"])
        self.assertIn("update_goal", agent.client.requests[1]["messages"][-1]["content"])
        self.assertEqual(self.session.data["goal"]["status"], "complete")
        self.assertNotIn("premature", "".join(t for _, t in self.ui.fragments()))
        self.assertTrue(agent.run("another task"))
        self.assertNotIn("update_goal", str(agent.client.requests[-1]["tools"]))
        self.assertEqual(self.session.messages, validate_and_repair(self.session.messages))

    def test_unverified_finals_are_bounded_and_do_not_claim_success(self):
        agent = self.agent(*[completion("finished") for _ in range(3)])
        self.assertFalse(self.pursue(agent))
        self.assertEqual((self.session.data["status"], self.session.data["goal"]["status"]), ("stalled", "paused"))
        self.assertEqual(len(agent.client.requests), 3)

    def test_status_only_loop_stops_without_spending_another_request(self):
        agent = self.agent(*(tools(report("active", "no change", str(i))) for i in range(3)))
        self.assertFalse(self.pursue(agent))
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        self.assertEqual(len(agent.client.requests), 3)
        self.assertTrue(self.pursue(self.agent(tools(report()), completion()), None, resume=True))

    def test_repeated_terminal_audits_cannot_extend_a_status_only_loop(self):
        agent = self.agent(*(tools(report("complete", cid=str(i))) for i in range(4)))
        self.assertFalse(self.pursue(agent))
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        self.assertEqual(len(agent.client.requests), 4)

    def test_third_round_terminal_audit_still_allows_a_final_answer(self):
        agent = self.agent(tools(report("active", cid="first")), tools(report("active", cid="second")),
                           tools(report()), completion())
        self.assertTrue(self.pursue(agent))

    def test_pending_input_invalidates_completion_even_at_round_limit(self):
        agent = self.agent(tools(report()), completion(), max_rounds=2)
        self.ui.has_pending_inputs = lambda: True
        self.assertFalse(self.pursue(agent))
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        self.assertTrue(any(m.get("completion_deferred") for m in self.session.messages))

    def test_parked_jobs_follow_the_original_goal_across_an_intervening_task(self):
        first = self.agent(tools(call("r", "{}", "list_directory")), max_rounds=1)
        self.assertFalse(self.pursue(first))
        self.session.data["active_turn"]["jobs"] = ["old_job"]
        second = self.agent(completion("different task"))
        self.assertTrue(second.run("unrelated question"))
        self.assertTrue(goals.continuing(second))
        self.session.data["status"] = "interrupted"
        self.session.data["active_turn"]["jobs"] = ["other_job"]
        self.assertFalse(goals.continuing(second))
        resumed = self.agent(tools(report()), completion())
        self.assertTrue(self.pursue(resumed, None, resume=True))
        self.assertEqual(self.session.data["active_turn"]["start"], 0)
        self.assertEqual(self.session.data["paused_turns"][0]["jobs"], ["other_job"])
        observation = resumed.client.requests[0]["messages"][-1]
        self.assertEqual(json.loads(observation["content"])["error_code"], "UNKNOWN_JOB")
        self.assertEqual(self.session.messages, validate_and_repair(self.session.messages))

    def test_invalid_attachment_does_not_leave_an_unloadable_goal(self):
        self.agent(completion()).run("ordinary")
        agent = self.agent()
        with patch("miniagent.core.images.require_media", side_effect=ValueError("unreadable")):
            with self.assertRaisesRegex(ValueError, "unreadable"):
                goals.pursue(agent, "inspect", goals.Options(), attachments=[object()])
        self.assertNotIn("goal", self.session.data)
        self.session.close()
        self.assertNotIn("goal", self.new().load("latest").data)

    def test_new_work_after_an_audit_invalidates_it(self):
        agent = self.agent(tools(report()), tools(call("ls", "{}", "list_directory")),
                           completion(), tools(report("blocked", "Need sample data", "b")), completion())
        self.assertFalse(self.pursue(agent))
        self.assertEqual(self.session.data["goal"]["status"], "blocked")
        self.assertEqual(self.session.data["goal"]["evidence"], "Need sample data")
        self.assertEqual(len(agent.client.requests), 5)
        self.assertTrue(self.pursue(self.agent(tools(report(cid="ok")), completion()), None, resume=True))

    def test_validate_scope_and_terminal_call_isolation(self):
        self.assertEqual(self.tools.execute("update_goal", {"status": "complete", "evidence": "ok"})["error_code"],
                         "PERMISSION_DENIED")
        self.tools.profile = {"tools": ["read_file"]}
        with self.assertRaisesRegex(ValueError, "update_goal"):
            self.pursue(self.agent())
        self.assertNotIn("goal", self.session.data)
        self.tools.profile = None
        self.tools.permission_mode = lambda: "read-only"
        agent = self.agent(tools(report("other", cid="1")), tools(report(evidence="   ", cid="2")),
                           tools(report(cid="3"), call("4", "{}", "list_directory")),
                           tools(report("active", "found input", "5")), tools(report(cid="6")), completion())
        self.assertTrue(self.pursue(agent))
        results = [json.loads(m["content"]) for m in self.session.messages if m["role"] == "tool"]
        self.assertEqual([r["ok"] for r in results], [False, False, False, True, True, True])
        self.assertNotIn("run_command", str(agent.client.requests[0]["tools"]))

    def test_required_job_prevents_terminal_update(self):
        self.tools.bind_session(self.session)
        self.session.data["goal"] = {"status": "active", "used": 0}
        self.session.data["active_turn"] = {"jobs": ["running"]}
        result = self.tools.execute("update_goal", {"status": "complete", "evidence": "started a command"})
        self.assertFalse(result["ok"])
        self.assertIn("job", result["error"])

    def test_check_requires_real_success_and_invalidation_after_a_write(self):
        self.ui.approval = "trust"
        python_command = python_commands(self)
        check = python_command("print('verified')")

        def run(cid):
            return tools(call(cid, json.dumps({"command": check}), "run_command"))
        edit = tools(call("write", '{"path":"file","content":"x"}', "write_file"))
        agent = self.agent(tools(report(cid="early")), run("a"), edit, tools(report(cid="stale")),
                           run("b"), tools(report()), completion())
        self.assertTrue(self.pursue(agent, check=check))
        self.assertTrue(any(json.dumps(check, ensure_ascii=False) in (m.get("content") or "")
                            for m in agent.client.requests[0]["messages"]))
        outcomes = {m["tool_call_id"]: json.loads(m["content"])["ok"]
                    for m in self.session.messages if m["role"] == "tool"}
        self.assertEqual(outcomes, dict(early=False, a=True, write=True, stale=False, b=True, audit=True))
        self.assertTrue(self.session.data["goal"]["passed"])

    def test_limits_are_visible_at_milestones_without_persisting_stale_counts(self):
        first = self.agent(metered(tools(call("list", "{}", "list_directory"))),
                           metered(tools(report())), metered(completion()), max_rounds=3)
        self.assertTrue(self.pursue(first, tokens=60))
        notices = [r["messages"][-1]["content"] for r in first.client.requests]
        self.assertIn("3 model replies", notices[0])
        self.assertIn("60 input + output", notices[0])
        self.assertIn("separate replies", notices[1])
        self.assertNotIn("separate replies", notices[2])
        self.assertFalse(any("Remaining this run" in str(m) for m in self.session.messages))
        self.assertEqual(goals.budget_notice(self.session, 1, None), "")
        self.assertEqual(goals.budget_notice(self.session, 5, 50), "")
        self.assertIn("2 model replies", goals.budget_notice(self.session, 49, 50))

    def test_time_and_token_warnings_respect_remaining_budget(self):
        self.session.data["goal"] = dict(status="active", audit_from=0, until=2000, tokens=1000, used=840)
        with patch("miniagent.goals.time.time", return_value=1900):
            note = goals.budget_notice(self.session, 5, None)
        self.assertIn("100s until", note)
        self.assertIn("160 input + output", note)
        self.assertNotIn("model replies", note)

    def test_check_follows_only_matching_task_across_polls(self):
        goal = self.session.data["goal"] = dict(status="active", check="python tests.py")
        self.session.data["active_turn"] = {"jobs": []}
        result = dict(ok=True, purpose="task", complete=True, exit_code=0, job_id="job")
        def run(options, **extra):
            args = {"command": goal["check"], **options}
            goals.observe(self.session, call("a", json.dumps(args), "run_command")["function"], {**result, **extra})
        for opts in ({"cwd": "other"}, {"command": "python tests.py || true"}, {"sudo": True}):
            run(opts)
            self.assertFalse(goal["passed"])
        for kwargs in ({"exit_code": 1}, {"ok": False}, {"purpose": "launch"}, {"complete": False}):
            run({}, **kwargs)
            self.assertFalse(goal["passed"])
        goals.observe(self.session, {"name": "poll_command"}, {**result, "job_id": "other"})
        self.assertFalse(goal["passed"])
        goals.observe(self.session, {"name": "poll_command"}, result)
        self.assertTrue(goal["passed"])
        self.session.data["active_turn"]["jobs"].append("parallel")
        run({})
        self.assertFalse(goal["passed"])
        self.session.data["active_turn"]["jobs"].clear()
        run({"cwd": "."})
        self.assertTrue(goal["passed"])
        goals.invalidate_check(self.session)
        self.assertFalse(goal["passed"])

    def test_check_cannot_replay_after_resume_and_can_report_blocked(self):
        check = "echo verified"
        with self.assertRaisesRegex(ValueError, "敏感"):
            self.pursue(self.agent(), check="echo test-secret-key")
        agent = self.agent(tools(report("active")), max_rounds=1)
        self.assertFalse(self.pursue(agent, check=check))
        self.session.data["goal"]["passed"] = True
        self.session.save()
        self.session.close()
        self.session = self.new().load("latest")
        with self.assertRaisesRegex(ValueError, "原验收命令"):
            self.pursue(self.agent(), None, resume=True, check="echo something")
        self.tools.permission_mode = lambda: "read-only"
        agent = self.agent(tools(report(cid="early")), tools(report("blocked", "No shell", "end")), completion())
        self.assertFalse(self.pursue(agent, None, resume=True))
        self.assertEqual(self.session.data["goal"]["status"], "blocked")
        self.assertFalse(self.session.data["goal"]["passed"])
        self.assertEqual(self.manager.list_jobs(), [])

    def test_check_quoted_command_options(self):
        text = r"""--check 'python "C:\my project\run.py"' --tokens 75 fix quoted paths"""
        self.assertEqual(parse(text), ("fix quoted paths", goals.Options(tokens=75, check=r'python "C:\my project\run.py"')))
        for bad in ('--check "" x', '--check x y', '--check "a" --check "b" x',
                    'resume --check "b"', '--check "a\nb" x', '--check "abc'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(bad)

    def test_budget_includes_cached_tokens_and_blocks_unexecuted_calls_in_pairs(self):
        command = call("edit", '{"path":"never","content":"x"}', "write_file")
        agent = self.agent(metered(tools(command, call("inspect", "{}", "list_directory"))))
        self.assertFalse(self.pursue(agent, tokens=14))
        goal = self.session.data["goal"]
        self.assertEqual((goal["status"], goal["used"]), ("budget_limited", 14))
        self.assertFalse((self.root / "never").exists())
        observations = [m for m in self.session.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in observations], ["edit", "inspect"])
        self.assertTrue(all(json.loads(m["content"])["error_code"] == "GOAL_LIMIT" for m in observations))
        with self.assertRaisesRegex(ValueError, "预算"):
            self.pursue(self.agent(), None, resume=True)
        resumed = self.agent(metered(tools(report())), metered(completion()))
        self.assertTrue(self.pursue(resumed, None, resume=True, tokens=100))
        self.assertEqual(self.session.data["goal"]["used"], 42)
        self.assertFalse((self.root / "never").exists())

    def test_missing_usage_with_explicit_token_limit_prevents_another_request(self):
        agent = self.agent(tools(call("read", "{}", "list_directory")))
        self.assertFalse(self.pursue(agent, tokens=100))
        self.assertTrue(self.session.data["goal"]["missing"])
        self.assertEqual(len(agent.client.requests), 1)

    def _exhaust_budget_during_compression(self, summary, keep):
        self.session.append({"role": "user", "content": "earlier task"})
        self.session.append({"role": "assistant", "content": "previous decision"})
        args = json.dumps(dict(summary=summary, keep=keep, compress_users=[]))
        agent = self.agent(metered(tools(call("strategy", args, "compact_context"))))
        agent.compaction_threshold = lambda: 0
        self.assertFalse(self.pursue(agent, tokens=14))
        self.assertEqual(len(agent.client.requests), 1)
        goal = self.session.data["goal"]
        self.assertEqual((goal["status"], goal["used"]), ("budget_limited", 14))
        self.assertEqual(self.session.messages[1]["content"], "previous decision")
        self.assertEqual(self.session.messages[-1]["content"], "inspect")

    def test_exhausted_budget_prevents_summary_shortening_request(self):
        self._exhaust_budget_during_compression("x" * 6001, [])

    def test_exhausted_budget_prevents_selection_repair_request(self):
        self._exhaust_budget_during_compression("previous decision", [{"id": 99}])

    def test_interrupted_checkpoint_restore_requires_explicit_resume_and_fresh_audit(self):
        agent = self.agent(tools(report(evidence="test-secret-key")), APIError("offline"))
        with self.assertRaises(APIError):
            self.pursue(agent, "inspect test-secret-key")
        path = self.session.path
        self.session.close()
        self.assertNotIn("test-secret-key", path.read_text(encoding="utf-8"))
        self.session = self.new().load("latest")
        self.assertEqual(self.session.data["goal"]["status"], "paused")
        resumed = self.agent(completion("draft"), tools(report(cid="again")), completion("ready"))
        self.assertFalse(resumed.client.requests)
        self.assertTrue(self.pursue(resumed, None, resume=True))
        self.assertEqual(len(resumed.client.requests), 3)
        self.assertEqual(sum(m["role"] == "tool" for m in self.session.messages), 2)

    def test_journal_recovers_active_checkpoint_as_paused(self):
        captured = []
        agent = self.agent(metered(tools(report("active", "ran tests"))), completion(), max_rounds=1)
        self.ui.result = lambda *a, **kw: captured.append(read_checkpoint(self.session.path))
        self.assertFalse(self.pursue(agent))
        data, = captured
        self.assertEqual(data["goal"]["evidence"], "ran tests")
        self.assertEqual(data["goal"]["used"], 14)
        goals.restore(data, live=True)
        self.assertEqual(data["goal"]["status"], "active")
        goals.restore(data, live=False)
        self.assertEqual(data["goal"]["status"], "paused")
        for field, value in (("status", []), ("objective", ""), ("start", -1), ("used", True), ("until", 2**62)):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "goal"):
                goals.restore({**data, "goal": {**data["goal"], field: value}}, live=False)

    def test_contract_survives_compaction_and_detour_without_escalation(self):
        first = self.agent(tools(call("r", "{}", "list_directory")), max_rounds=1)
        self.assertFalse(self.pursue(first, "keep the original scope"))
        self.assertTrue(self.agent(completion()).run("unrelated question"))
        with self.assertRaisesRegex(ValueError, "已有"):
            self.pursue(self.agent(), "replacement")
        self.session.data.update(summary="old memory", context_start=len(self.session.messages))
        resumed = self.agent(tools(report()), completion())
        self.assertTrue(self.pursue(resumed, None, resume=True))
        messages = resumed.client.requests[0]["messages"]
        self.assertTrue(any(m["role"] == "user" and "keep the original scope" in m["content"] for m in messages))
        self.assertFalse(any(m["role"] == "system" and "keep the original scope" in m["content"] for m in messages))

    def test_progress_panel_contains_only_recent_accepted_records_of_current_goal(self):
        from miniagent import goal_commands
        app = Mock(session=self.session, ui=self.ui)
        self.assertTrue(self.pursue(self.agent(tools(report(evidence="old record")), completion())))
        updates = [tools(report("other", "rejected", "invalid"))]
        for i in range(7):
            updates.extend([tools(call(f"r{i}", "{}", "list_directory")),
                            tools(report("active", f"progress {i} test-secret-key", f"a{i}"))])
        self.assertFalse(self.pursue(self.agent(*updates, max_rounds=len(updates)), "new target"))
        before = len(self.session.messages)
        view = goal_commands.panel(app).text()
        self.assertIn("new target", view)
        self.assertIn("progress 2", view)
        self.assertIn("progress 6", view)
        for hidden in ("old record", "progress 1", "rejected", "test-secret-key"):
            self.assertNotIn(hidden, view)
        self.assertEqual(view.count("模型记录"), 5)
        self.assertEqual(before, len(self.session.messages))
        with self.assertRaises(ValueError):
            goal_commands.running(app, "clear")
        with self.assertRaises(ValueError):
            goal_commands.command(app, "pause")

    def test_deadline_stops_a_wait_and_restores_cancellation_hooks(self):
        agent = self.agent()
        agent.client.cancel = Mock()
        agent.client.config.max_retries = 2
        agent.client.persistent_reconnect = False
        def wait(*args, **kwargs):
            self.assertTrue(agent.client.persistent_reconnect)
            self.assertTrue(agent.client.cancel_event.wait(5))
            raise KeyboardInterrupt
        agent.client.complete = wait
        self.assertFalse(self.pursue(agent, until=int(time.time()) + 2))
        self.assertIsNone(agent.client.cancel_event)
        self.assertFalse(agent.client.persistent_reconnect)
        self.assertIsNone(self.ui._cancel_event)
        self.assertEqual(self.session.data["goal"]["status"], "budget_limited")
        with self.assertRaisesRegex(ValueError, "截止"):
            self.pursue(self.agent(), None, resume=True)

    def test_goal_command_preserves_paths_and_validates_limits(self):
        with patch("miniagent.goals.datetime", wraps=datetime) as dt:
            dt.now.return_value = datetime(2026, 12, 31, 23, 0)
            prompt, options = parse('--until 09:00 --tokens 123 read "C:\\中文 path"\nthen test')
            self.assertEqual(options, goals.Options(False, int(datetime(2027, 1, 1, 9).timestamp()), 123))
            self.assertEqual(prompt, 'read "C:\\中文 path"\nthen test')
        self.assertEqual(parse("resume --tokens 99"), (None, goals.Options(True, tokens=99)))
        self.assertEqual(parse("-- resume feature")[0], "resume feature")
        for text in ("resume objective", "--until 25:00 x", "--tokens -1 x", "--until", "--tokens 10"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse(text)
