import copy
import io
import json
import os
import tempfile
import unittest
from tests.storage_case import StorageCase
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from miniagent.cli import main
from miniagent.security import Redactor
from miniagent.ui import Terminal
from miniagent.sessions import Session
from miniagent.storage import workspace_root


def completion(content="done", calls=None):
    message = {"role": "assistant", "content": content, "phase": "commentary" if calls else "final_answer"}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}], "usage": {}}


class CLITests(StorageCase):
    def test_short_and_full_help(self):
        for option in ("--help", "--help-all"):
            with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as exit_info:
                main([option])
            self.assertEqual(exit_info.exception.code, 0)
            self.assertIn("--resume", out.getvalue())
            self.assertIn("--help-all", out.getvalue())
            self.assertEqual("--phase-diagnostics" in out.getvalue(), option == "--help-all")

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        patched = patch("miniagent.config.user_directory", return_value=self.workspace / "profile")
        patched.start()
        self.addCleanup(patched.stop)

    def invoke(self, arguments, responses=(), stdin="", *, events=False, tty=False):
        source = io.StringIO(stdin)
        source.isatty = lambda: tty
        queued = iter(responses)
        requests = []
        self.reconnect_flags = []
        self.request_tools = []

        class Client:
            def __init__(inner, config, key):
                inner.config = config

            def complete(inner, messages, tools=None, on_text=None, stream=True, on_tool=None, *, on_summary=None, on_reasoning=None, on_thinking=None, phase_diagnostics=False):
                requests.append(copy.deepcopy(messages))
                self.request_tools.append({tool['function']['name'] for tool in tools or []})
                self.reconnect_flags.append(inner.persistent_reconnect)
                result = copy.deepcopy(next(queued))
                if phase_diagnostics:
                    result['phase_diagnostic'] = {'transport': 'chat/sse'}
                if on_text and result["choices"][0]["message"].get("content"):
                    on_text(result["choices"][0]["message"]["content"])
                return result

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("miniagent.cli.load_api_key", return_value="test-secret-key") as keys, patch("miniagent.cli.ChatClient", Client), patch("sys.stdin", source), redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["--workspace", str(self.workspace), "--plain", *arguments])
        if events:
            return status, [json.loads(line) for line in stdout.getvalue().splitlines()], stderr.getvalue()
        return status, stdout.getvalue() + stderr.getvalue(), requests, keys.call_count

    def test_json_pairs_tool_events_without_disclosing_inputs_or_output(self):
        from tests.test_core import call
        (self.workspace / "private").write_text("sensitive body", encoding="utf-8")
        action = call("c1", '{"path":"private"}', "read_file")
        first = completion(None, [action])
        first["usage"] = {"prompt_tokens": 45, "completion_tokens": 2}
        code, rows, err = self.invoke(["--json", "--no-save", "-p", "original user text"],
                                      [first, completion("中文 test-secret-key")], events=True)
        self.assertEqual(code, 0)
        self.assertEqual([r["type"] for r in rows], [
            "run.started", "model.response", "tool.requested", "tool.result", "model.response", "run.finished"])
        self.assertIsNone(rows[0]["session_id"])
        self.assertFalse(any("goal_progress" in row for row in rows))
        self.assertEqual(rows[1]["usage"]["prompt"], 45)
        self.assertEqual(rows[2]["name"], "read_file")
        self.assertEqual(rows[2]["call_id"], rows[3]["call_id"])
        self.assertTrue(rows[3]["ok"])
        self.assertEqual(rows[-1]["text"], "中文 [REDACTED]")
        self.assertNotIn("test-secret-key", err)
        for private in ("private", "sensitive body", "original user text", "test-secret-key"):
            self.assertNotIn(private, str(rows))

    def test_json_resume_excludes_old_results_and_deferred_answers(self):
        from tests.test_goals import review
        code, first, _ = self.invoke(["--goal", "--max-rounds", "1", "--json", "inspect"],
                                     [completion("discarded"), review("continue")], events=True)
        self.assertEqual(code, 1)
        self.assertEqual(first[-1]["status"], "paused")
        self.assertTrue(first[1]["deferred"])
        self.assertNotIn("discarded", str(first))
        code, second, _ = self.invoke(["--goal", "--resume", first[0]["session_id"], "--json"],
                                      [completion("needs data"), review("blocked")], events=True)
        self.assertEqual(code, 1)
        self.assertEqual(second[0], first[0])
        self.assertGreater(second[1]["index"], first[1]["index"])
        progress = dict(used_tokens=0, usage_missing=True)
        self.assertEqual(second[-1], dict(type="run.finished", text="needs data", status="blocked", exit_code=1,
                                          goal_progress=progress))
        self.assertNotIn("discarded", str(second))

    def test_json_goal_reviews_after_observing_required_job_across_resume(self):
        from tests.process_fixtures import python_commands
        from tests.test_core import call
        from tests.test_goals import metered, review, tools

        python_command = python_commands(self)
        command = python_command("from pathlib import Path; open('runs','a').write('x'); "
                                 "raise SystemExit(0 if Path('ready').is_file() else 7)")
        flags = ["--json", "--trust", "--goal"]

        def launch(cid):
            args = json.dumps(dict(command=command, background=True))
            return tools(call(cid, args, "run_command"))

        def run(options, replies, exit_code):
            code, rows, _ = self.invoke([*flags, "--max-rounds", "3", *options],
                                        [metered(reply) for reply in replies], events=True)
            self.assertEqual(sum(r.get("name") == "run_command" for r in rows), 1)
            results = {r["call_id"]: r for r in rows if r["type"] == "tool.result"}
            self.assertEqual([r["exit_code"] for r in results.values() if r["complete"]], [exit_code])
            self.assertNotIn("premature", str(rows))
            self.assertNotIn(command, str(rows))
            return code, rows, results

        code, first, results = run(["verify"], [launch("bad"), completion("premature"),
                                                completion("failed"), review("continue", "Check failed")], 7)
        self.assertEqual((code, first[-1]["status"]), (1, "paused"))
        self.assertTrue(first[-2]["deferred"])
        self.assertEqual((self.workspace / "runs").read_bytes(), b"x")

        (self.workspace / "ready").touch()
        code, second, results = run(["--resume", first[0]["session_id"]],
                                    [launch("good"), completion("premature"), completion("verified"), review()], 0)
        self.assertNotIn("bad", results)
        self.assertEqual((self.workspace / "runs").read_bytes(), b"xx")
        self.assertFalse(second[-2]["deferred"])
        self.assertEqual((code, second[-1]["status"], second[-1]["text"]), (0, "complete", "verified"))
        self.assertEqual(second[-1]["goal_progress"]["used_tokens"], 8 * 14)

    def test_json_reports_goal_totals_across_restarts_without_exporting_the_contract(self):
        from tests.test_goals import metered, review
        code, first, err = self.invoke(["--json", "--goal", "--max-rounds", "1", "private-objective"],
                                       [metered(completion("draft")), metered(review("continue", "private-gap"))],
                                       events=True)
        self.assertEqual((code, first[-1]["status"]), (1, "paused"))
        self.assertIn("目标复核 · 继续：private-gap", err)
        self.assertEqual(first[-1]["goal_progress"], first[1]["goal_progress"])
        self.assertEqual(first[1]["goal_progress"]["used_tokens"], 28)
        code, second, _ = self.invoke(["--json", "--goal", "--resume", first[0]["session_id"]],
                                      [metered(completion("blocked")), metered(review("blocked"))],
                                      events=True)
        self.assertEqual(code, 1)
        self.assertEqual(second[1]["goal_progress"]["used_tokens"], 56)
        self.assertEqual(second[-1]["goal_progress"], dict(used_tokens=56, usage_missing=False))
        self.assertNotIn("private-", str(first + second))

    def test_json_failure_and_no_permission_bypass(self):
        from tests.test_core import call
        action = call("edit", '{"path":"unsafe","content":"x"}', "write_file")
        for mode in ("--ask", "--read-only"):
            code, rows, _ = self.invoke(["--json", mode, "--no-save", "inspect"],
                                         [completion(None, [action]), completion("denied")], events=True)
            self.assertEqual(code, 0)
            self.assertFalse(rows[3]["ok"])
            self.assertFalse((self.workspace / "unsafe").exists())
        code, rows, _ = self.invoke(["--json", "--goal", "--resume", "unknown"], events=True)
        self.assertEqual(code, 1)
        self.assertEqual(rows, [dict(type="run.finished", text=None, status="error", exit_code=1)])
        for options in ([], ["--list-skills"], ["--list-sessions", "query"]):
            with self.subTest(options=options), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                main(["--json", *options])

    def test_plan_opt_in_changes_tools_only_for_this_run(self):
        prompts = []
        for flags in ([], ["--update-plan"], []):
            code, output, requests, _ = self.invoke([*flags, "-p", "test"], [completion()])
            self.assertEqual(code, 0, output)
            self.assertEqual("update_plan" in self.request_tools[0], bool(flags))
            prompts.append(requests[0][0]["content"])
        self.assertEqual(len(set(prompts)), 1)

    def test_goal_cli_explicit_resume_and_clear(self):
        from tests.test_goals import review
        code, output, _, _ = self.invoke(["--goal", "--max-rounds", "1", "-p", "verify"],
                                         [completion("unverified draft"), review("continue")])
        self.assertEqual(code, 1, output)
        self.assertIn("已暂停", output)
        code, output, requests, _ = self.invoke(["--resume"], stdin="/goal\n/quit\n")
        self.assertEqual(code, 0, output)
        self.assertIn("verify", output)
        self.assertNotIn("unverified draft", output)
        self.assertFalse(requests)
        code, output, requests, _ = self.invoke(["--resume", "--goal"], [completion("finished"), review()])
        self.assertEqual(code, 0, output)
        self.assertIn("finished", output)
        self.assertIn("已完成", output)
        self.assertEqual(len(requests), 2)
        code, output, requests, _ = self.invoke(["--resume"], stdin="/goal clear\n/goal\n/quit\n")
        self.assertEqual(code, 0, output)
        self.assertIn("暂无目标", output)
        self.assertFalse(requests)

    def test_goal_slash_command_and_cli_blocked_exit(self):
        from tests.test_goals import review
        code, output, requests, _ = self.invoke(["--read-only", "--no-save"], [completion(), review()],
                                                stdin="/goal inspect\n/goal\n/quit\n")
        self.assertEqual(code, 0, output)
        self.assertIn("已完成", output)
        self.assertEqual(requests[0][-1]["content"], "inspect")
        code, output, _, _ = self.invoke(["--goal", "inspect"], [completion("missing data"), review("blocked")])
        self.assertEqual(code, 1, output)
        self.assertIn("受阻", output)
        self.assertEqual(self.reconnect_flags, [True, True])

    def test_goal_flag_constraints(self):
        from miniagent.cli import parse_options
        for args in (["--goal"], ["--goal-until", "09:00", "-p", "work"],
                     ["--goal-check", "test", "work"], ["--goal", "--resume", "--goal-check", "test"],
                     ["--goal", "--view", "latest"], ["--goal", "--resume", "--clarify"],
                     ["--goal", "-p", "work", "--goal-tokens", "100"]):
            with self.subTest(args=args), self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                parse_options(args)

    def test_interactive_work_uses_persistent_retries_without_goal_or_review(self):
        with patch('miniagent.cli.credentials', return_value='test-secret-key'), \
                patch('miniagent.cli.ModelCache.start_background_tasks'):
            code, output, _, _ = self.invoke(['--provider', 'openai', '--no-save'], [completion()],
                                             stdin='inspect\n/quit\n', tty=True)
        self.assertEqual(code, 0, output)
        self.assertEqual(self.reconnect_flags, [True])

    def test_noninteractive_requests_use_limited_retries(self):
        for args, stdin in ((["-p", "one shot"], ""), ([], "piped\n/quit\n")):
            with self.subTest(args=args):
                code, _, _, _ = self.invoke(args, [completion()], stdin=stdin)
                self.assertEqual(code, 0)
                self.assertEqual(self.reconnect_flags, [False])

    def test_one_shot_saves_redacted_conversation_and_displays_answer(self):
        code, output, requests, _ = self.invoke(["-p", "test-secret-key test"], [completion("finished test-secret-key")])
        self.assertEqual(code, 0)
        self.assertIn("finished [REDACTED]", output)
        self.assertNotIn("test-secret-key", output)
        files = list((workspace_root(self.workspace) / "sessions").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertNotIn("test-secret-key", files[0].read_text(encoding="utf-8"))
        self.assertNotIn("test-secret-key", json.dumps(requests))

    def test_deepseek_completed_thinking_is_visible_and_display_metadata_is_local(self):
        first = completion("progress")
        first["choices"][0]["message"].update(phase="commentary", reasoning_content="sample step")
        code, output, requests, _ = self.invoke(["--provider", "deepseek", "test"], [first, completion()])
        self.assertEqual(code, 0)
        self.assertIn("思考过程", output)
        self.assertEqual(output.count("sample step"), 1)
        self.assertNotIn("deepseek_thinking", str(requests[-1]))
        self.assertNotIn("summary_seconds", str(requests[-1]))

    def test_no_save_creates_no_session_files(self):
        code, _, _, _ = self.invoke(["--no-save", "say hello"], [completion("hello")])
        self.assertEqual(code, 0)
        self.assertFalse((self.workspace / ".miniagent").exists())

    def test_phase_diagnostics_flag_shows_fallback_without_sending_or_saving_trace(self):
        draft = completion('draft answer')
        draft['choices'][0]['message'].pop('phase')
        code, output, requests, _ = self.invoke(['--phase-diagnostics', 'answer'], [draft])
        self.assertEqual(code, 0)
        self.assertEqual(output.count('阶段诊断：'), 1)
        self.assertEqual(len(requests), 1)
        self.assertIn('"transport": "chat/sse"', output)
        self.assertNotIn('phase_diagnostic', json.dumps(requests))
        saved, = (workspace_root(self.workspace) / "sessions").glob('*.json')
        self.assertNotIn('phase_diagnostic', saved.read_text(encoding='utf-8'))
        history = json.loads(saved.read_text(encoding='utf-8'))['messages']
        self.assertEqual(len(history), 2)
        self.assertEqual(history[-1]['content'], 'draft answer')
        self.assertNotIn('phase', history[-1])
        terminal = Terminal(Redactor(), plain=True)
        terminal.restore(history)
        restored = ''.join(text for _, text in terminal.fragments())
        for text in (output, restored):
            self.assertEqual(text.count('draft answer'), 1)
            self.assertNotIn('回复阶段未确认', text)

    def test_cancelled_input_does_not_stop_background_work(self):
        with patch('miniagent.cli.Terminal.read', side_effect=[KeyboardInterrupt(), '/quit']), \
                patch('miniagent.cli.ProcessManager.close') as close:
            code, output, requests, _ = self.invoke(['--no-save'])
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertNotIn('已中断', output)
        self.assertNotIn('后台任务已停止', output)
        close.assert_called_once()  # Final exit cleanup only.

    def test_noninteractive_denies_mutation_and_shell_but_returns_observations(self):
        calls = [{"id": "file", "type": "function", "function": {"name": "write_file", "arguments": '{"path":"new.txt","content":"data"}'}},
                 {"id": "shell", "type": "function", "function": {"name": "run_command", "arguments": '{"command":"echo should-not-run"}'}}]
        code, _, requests, _ = self.invoke(["--ask", "--no-save", "do work"], [completion(None, calls), completion("permission needed")])
        self.assertEqual(code, 0)
        self.assertFalse((self.workspace / "new.txt").exists())
        results = [json.loads(item["content"]) for item in requests[1] if item["role"] == "tool"]
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result["ok"] is False for result in results))
        self.assertTrue(results[1]["denied"])

    def test_default_trust_authorizes_reviewed_file_creation(self):
        calls = [{"id": "file", "type": "function", "function": {"name": "write_file", "arguments": '{"path":"new.txt","content":"data"}'}}]
        code, output, _, _ = self.invoke(["--no-save", "write file"], [completion(None, calls), completion("created")])
        self.assertEqual(code, 0)
        self.assertEqual((self.workspace / "new.txt").read_text(encoding="utf-8"), "data")
        self.assertIn("new.txt", output)

    def test_resume_selects_credentials_before_request_and_honors_overrides(self):
        saved = Session(self.workspace, "openai", "old-model")
        saved.append({"role": "user", "content": "work"})
        saved.close()
        for extra, model in (([], "old-model"), (["--model", "override"], "override")):
            with patch("miniagent.cli.load_api_key", return_value="key") as load, \
                    redirect_stdout(io.StringIO()), patch("sys.stdin", io.StringIO("/exit\n")):
                self.assertEqual(main(["-C", str(self.workspace), "--plain", "--resume", "latest",
                                       "--no-save", "--max-output-tokens", "65536", *extra]), 0)
            config = load.call_args.args[0]
            self.assertEqual((config.provider, config.model, config.max_tokens), ("openai", model, 65536))

    def test_resume_repairs_pending_call_and_waits_for_new_prompt(self):
        saved = Session(self.workspace, "deepseek", "fake-model")
        saved.append({"role": "user", "content": "old work"})
        saved.append({"role": "assistant", "content": None, "tool_calls": [
            {"id": "old-call", "type": "function", "function": {"name": "write_file", "arguments": '{"path":"must-not-replay.txt","content":"no"}'}}]})
        saved.close()
        code, _, requests, _ = self.invoke(["--resume", saved.data["id"]], stdin="/exit\n")
        self.assertEqual(code, 0)
        self.assertEqual(requests, [])
        self.assertFalse((self.workspace / "must-not-replay.txt").exists())
        code, _, requests, _ = self.invoke(["--resume", saved.data["id"], "-p", "inspect previous state"], [completion("needs inspection")])
        self.assertEqual(code, 0)
        result = next(item for item in requests[0] if item["role"] == "tool")
        self.assertTrue(json.loads(result["content"])["interrupted"])
        self.assertEqual(requests[0][-1]["content"], "inspect previous state")
        self.assertFalse((self.workspace / "must-not-replay.txt").exists())

    def test_list_sessions_never_prompts_for_key_or_calls_model(self):
        saved = Session(self.workspace, "deepseek", "fake-model")
        saved.append({"role": "user", "content": "previous task"})
        self.addCleanup(saved.close)
        code, output, requests, key_count = self.invoke(["--list-sessions"])
        self.assertEqual(code, 0)
        self.assertIn("previous task", output)
        self.assertEqual(requests, [])
        self.assertEqual(key_count, 0)

    def test_shortcut_hint_only_for_interactive_long_command_with_matching_shortcut(self):
        suffix = '.cmd' if os.name == 'nt' else ''
        full = self.workspace / ('miniagent' + suffix)
        short = self.workspace / ('ma' + suffix)
        full.write_bytes(b'launcher')
        short.write_bytes(b'launcher')
        short.chmod(0o755)
        for source, tty, expected in [(full, True, True), (short, True, False), (full, False, False),
                                      (None, True, False)]:
            if source is None:
                short.write_bytes(b'other')
            with patch.dict(os.environ, {'MINIAGENT_LAUNCHER': str(source or full), 'PATH': str(self.workspace)}):
                code, output, _, _ = self.invoke(['--no-save', '--no-update-check', '--provider', 'deepseek'],
                                                  stdin='/exit\n', tty=tty)
                self.assertEqual(code, 0, output)
                self.assertEqual('直接输入 ma' in output, expected, output)

    def test_interactive_clear_starts_new_memory_and_help_does_not_call_model(self):
        code, output, requests, _ = self.invoke(["--no-save"], [completion("first answer"), completion("second answer")],
                                               stdin="/help\nfirst task\n/clear\nsecond task\n/exit\n")
        self.assertEqual(code, 0)
        self.assertIn("/resume", output)
        self.assertEqual(len(requests), 2)
        self.assertNotIn("first task", json.dumps(requests[1]))
        self.assertEqual(requests[1][-1]["content"], "second task")
        self.assertFalse((self.workspace / ".miniagent").exists())


if __name__ == "__main__":
    unittest.main()
