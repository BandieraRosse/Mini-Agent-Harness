"""Behavioral coverage for interactive commands, without a network or real TTY."""

import copy
import io
import json
import tempfile
import unittest
from tests.storage_case import StorageCase
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from miniagent.cli import main
from miniagent.sessions import Session
from miniagent.storage import workspace_root
from tests.test_cli import completion


def create_call(identifier, path):
    return completion(None, [{
        "id": identifier,
        "type": "function",
        "function": {"name": "write_file", "arguments": json.dumps({"path": path, "content": "created"})},
    }])


class CLIInteractionTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        patched = patch("miniagent.config.user_directory", return_value=self.workspace / "profile")
        patched.start()
        self.addCleanup(patched.stop)

    def invoke(self, stdin, responses=(), arguments=()):
        queued = iter(responses)
        requests, discovered = [], []

        class Client:
            def __init__(inner, config, key):
                inner.config = config

            def complete(inner, messages, tools=None, on_text=None, stream=True, on_tool=None, on_summary=None, on_reasoning=None, on_thinking=None):
                requests.append({"model": inner.config.model, "messages": copy.deepcopy(messages)})
                result = next(queued)
                if isinstance(result, BaseException):
                    raise result
                result = copy.deepcopy(result)
                content = result["choices"][0]["message"].get("content")
                if on_text and content:
                    on_text(content)
                return result

            def list_models(inner):
                discovered.append(inner.config.provider)
                return ["model-before", "model-after"]

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("miniagent.cli.load_api_key", return_value="test-secret-key"), \
                patch("miniagent.cli.ChatClient", Client), patch("sys.stdin", io.StringIO(stdin)), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            status = main(["--workspace", str(self.workspace), "--plain", "--model", "model-before", *arguments])
        return status, stdout.getvalue() + stderr.getvalue(), requests, discovered

    def test_model_switch_changes_next_request_and_keeps_conversation(self):
        status, output, requests, discovered = self.invoke(
            "first task\n/model model-after\nsecond task\n/quit\n", [completion("first answer"), completion("second answer")])
        self.assertEqual(status, 0)
        self.assertEqual([request["model"] for request in requests], ["model-before", "model-after"])
        self.assertEqual([item["content"] for item in requests[1]["messages"] if item["role"] != "system"],
                         ["first task", "first answer", "second task"])
        self.assertEqual(discovered, [])
        files = list((workspace_root(self.workspace) / "sessions").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text(encoding="utf-8"))["model"], "model-after")
        self.assertIn("对话上下文保留", output)

    def test_no_argument_model_picker_uses_provider_list(self):
        with patch("miniagent.cli.Terminal.choose", side_effect=["model-after", "low"]) as choose:
            status, _, requests, discovered = self.invoke("/model\nnext task\n/quit\n", [completion()], ["--no-save"])
        self.assertEqual(status, 0)
        self.assertEqual(discovered, ["deepseek"])
        self.assertEqual(requests[0]["model"], "model-after")
        options = choose.call_args_list[0].args[1]
        self.assertIn("切换 API 来源", options[0][1])
        self.assertEqual([item[0] for item in options[1:]], ["model-before", "model-after", "__miniagent_manual_model__"])

    def test_effort_picker_cancel_preserves_existing_model(self):
        with patch("miniagent.cli.Terminal.choose", side_effect=["model-after", None]) as choose:
            status, _, requests, _ = self.invoke("/model\nnext task\n/quit\n", [completion()], ["--no-save"])
        self.assertEqual(status, 0)
        self.assertIn("思考档位", choose.call_args.args[0])
        self.assertEqual(requests[0]["model"], "model-before")

    def test_stats_is_local_and_uses_the_restored_session(self):
        status, output, requests, _ = self.invoke(
            "create file\nfailed write\n/quit\n",
            [create_call("success", "sample.txt"), completion(),
             create_call("failure", ".env"), completion()], ["--verbose"])
        self.assertEqual(status, 0)
        self.assertIn("+created", output)
        results = [json.loads(item["content"]) for item in requests[-1]["messages"] if item["role"] == "tool"]
        self.assertEqual(results[0], {"ok": True, "path": "sample.txt", "created": True, "changed": True})
        self.assertEqual(results[1]["error_code"], "PATH_DENIED")

        status, output, requests, _ = self.invoke(
            "/resume latest\n/usage\n/stats write_file\n/usage audit\n/usage history 7\n/usage budget\n/quit\n")
        self.assertIn("PATH_DENIED 1", output)
        self.assertIn("其余固定请求", output)
        self.assertIn("会话 1 · 跳过 0", output)
        self.assertEqual(status, 0)
        self.assertEqual(requests, [])
        self.assertIn("write_file  2 次 | 失败 1 | 未知 0", output)
        self.assertIn("success  ok  参数", output)
        self.assertIn("failure  failed  参数", output)

    def test_turn_statistics_after_resume_without_new_model_requests(self):
        first = completion()
        first["usage"] = {"input_tokens": 1200, "output_tokens": 13,
                          "input_tokens_details": {"cached_tokens": 0}}
        status, _, _, _ = self.invoke("one\ntwo\n/quit\n", [first, completion()])
        self.assertEqual(status, 0)
        status, output, requests, _ = self.invoke("/resume latest\n/stats turns\n/quit\n")
        self.assertEqual((status, requests), (0, []))
        self.assertIn("#1  请求 1 次 | 输入 1,200（含缓存 0） | 输出 13（含推理 未知）", output)
        self.assertIn("#3  请求 1 次 | 输入 未知", output)

    def test_stats_distinguishes_automatic_polls_after_resume(self):
        session = Session(self.workspace, "custom", "fake")
        try:
            session.append({"role": "user", "content": "check"})
            for identifier in ("runtime_123", "model_123"):
                session.append({"role": "assistant", "content": None, "tool_calls": [{
                    "id": identifier, "type": "function",
                    "function": {"name": "poll_command", "arguments": '{"job_id":"j"}'}}]})
                session.append({"role": "tool", "tool_call_id": identifier, "content": '{"ok":true}'})
            session.save()
        finally:
            session.close()
        status, output, requests, _ = self.invoke("/resume latest\n/stats poll_command\n/quit\n")
        self.assertEqual(status, 0)
        self.assertEqual(requests, [])
        self.assertIn("模型发起 1 次 | 自动轮询 1 次", output)
        self.assertIn("runtime_123  自动轮询", output)

    def test_permissions_and_legacy_alias_change_actual_file_authorization(self):
        for index, (enable, disable) in enumerate((("/permissions", "/approval"), ("/approval", "/permissions"))):
            allowed, denied = f"allowed-{index}.txt", f"denied-{index}.txt"
            with self.subTest(enable=enable, disable=disable):
                status, _, requests, _ = self.invoke(
                    f"{enable} trust\nwrite allowed\n{disable} ask\nwrite denied\n/quit\n",
                    [create_call("allowed", allowed), completion("created"),
                     create_call("denied", denied), completion("permission needed")], ["--no-save"])
                self.assertEqual(status, 0)
                self.assertEqual((self.workspace / allowed).read_text(encoding="utf-8"), "created")
                self.assertFalse((self.workspace / denied).exists())
                results = [json.loads(item["content"]) for item in requests[-1]["messages"] if item["role"] == "tool"]
                self.assertTrue(results[0]["ok"])
                self.assertFalse(results[-1]["ok"])

    def test_no_argument_permissions_picker_applies_explicit_selection(self):
        with patch("miniagent.cli.Terminal.choose", return_value="trust") as choose:
            status, _, _, _ = self.invoke("/permissions\nwrite allowed\n/quit\n",
                                          [create_call("allowed", "selected.txt"), completion()], ["--no-save"])
        self.assertEqual(status, 0)
        self.assertEqual([item[0] for item in choose.call_args.args[1]], ["ask", "trust", "read-only"])
        self.assertTrue((self.workspace / "selected.txt").exists())

    def test_explicit_builtin_skill_after_reset_and_resume(self):
        saved = Session(self.workspace, "deepseek", "model-before")
        saved.append({"role": "user", "content": "old"})
        saved.append({"role": "assistant", "content": "done"})
        saved.close()
        for command in ("/new", "/clear", "/resume " + saved.data["id"]):
            with self.subTest(command=command):
                status, _, requests, _ = self.invoke(
                    command + "\n$skill-creator create demo\n/quit\n", [completion()], ["--no-auto-skills"])
                self.assertEqual(status, 0)
                self.assertTrue(any(
                    m["role"] == "user" and "MiniAgent runtime: Requested Skills for this turn" in m["content"]
                    and "system:skill-creator" in m["content"]
                    for m in requests[0]["messages"]
                ))

    def test_resume_latest_resolves_saved_session_before_saving_current(self):
        saved = Session(self.workspace, "deepseek", "session-model")
        saved.append({"role": "user", "content": "older task to resume"})
        saved.append({"role": "assistant", "content": "older answer"})
        saved.close()
        status, output, requests, _ = self.invoke("/resume latest\ncontinue older work\n/quit\n", [completion()])
        self.assertEqual(status, 0)
        self.assertIn(f"已恢复 {saved.data['id']}", output)
        self.assertEqual(requests[0]["model"], "session-model")
        self.assertEqual([item["content"] for item in requests[0]["messages"] if item["role"] != "system"],
                         ["older task to resume", "older answer", "continue older work"])

    def test_continue_after_interrupt_reuses_context_without_adding_message(self):
        status, output, requests, _ = self.invoke(
            "/continue\nfirst task\n/continue extra text\n/continue\n/continue\n/quit\n",
            [KeyboardInterrupt(), completion("resumed answer")])
        self.assertEqual(status, 0)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1], requests[0])
        self.assertEqual(output.count("当前会话没有可继续的任务"), 2)
        self.assertIn("/continue（不接受参数）", output)
        self.assertIn("已中断；输入 /continue", output)
        self.assertIn("resumed answer", output)
        path, = (workspace_root(self.workspace) / "sessions").glob("*.json")
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "complete")
        self.assertEqual([item["content"] for item in saved["messages"]], ["first task", "resumed answer"])

    def test_new_input_after_interrupt_keeps_history_without_stale_continue(self):
        status, output, requests, _ = self.invoke(
            "first\nfinish quickly\n/continue\n/jobs\n/quit\n", [KeyboardInterrupt(), completion()])
        self.assertEqual(status, 0)
        self.assertIn("当前会话没有可继续的任务", output)
        self.assertIn("当前没有进程记录", output)
        users = [m["content"] for m in requests[-1]["messages"] if m["role"] == "user"]
        self.assertEqual(users, ["first", "finish quickly"])

    def test_continue_after_limit_preserves_observed_tool_result(self):
        status, _, requests, _ = self.invoke(
            "write once\n继续\n/quit\n",
            [create_call("once", "once.txt"), completion()], ["--max-rounds", "1"])
        self.assertEqual(status, 0)
        self.assertEqual(len(requests), 2)
        first, resumed = (r["messages"] for r in requests)
        self.assertIn("1 model reply including this one", first[-1]["content"])
        self.assertEqual(first[-1], resumed[-1])
        self.assertEqual(resumed[:-3], first[:-1])
        self.assertEqual(resumed[-3]["tool_calls"][0]["id"], "once")
        result = resumed[-2]
        self.assertEqual(result["tool_call_id"], "once")
        self.assertTrue(json.loads(result["content"])["ok"])

    def test_busy_resume_watches_without_writing_to_other_session(self):
        owner = Session(self.workspace, "deepseek", "test")
        self.addCleanup(owner.close)
        owner.append({"role": "user", "content": "other terminal"})
        status, output, requests, _ = self.invoke(
            f"first task\n/resume {owner.data['id']}\nsecond task\n/quit\n",
            [completion(), completion()])
        self.assertEqual(status, 0)
        self.assertIn("只读查看", output)
        self.assertEqual(len(requests), 1)
        prompts = [m["content"] for m in requests[-1]["messages"] if m["role"] == "user"]
        self.assertEqual(prompts, ["first task"])
        self.assertEqual(len(owner.messages), 1)

    def test_clear_and_new_reset_context_with_distinct_screen_behavior(self):
        for command, clear_screen in (("/clear", True), ("/new", False)):
            with self.subTest(command=command), patch("miniagent.cli.Terminal.clear_history", autospec=True) as clear:
                status, _, requests, _ = self.invoke(f"first task\n{command}\nsecond task\n/quit\n",
                                                      [completion("first answer"), completion("second answer")], ["--no-save"])
                self.assertEqual(status, 0)
                clear.assert_called_once()
                self.assertEqual(clear.call_args.kwargs, {"clear_screen": clear_screen})
                self.assertEqual([item["content"] for item in requests[1]["messages"] if item["role"] != "system"], ["second task"])

    def test_status_reports_cumulative_usage_and_selected_model(self):
        first, second = completion("first answer"), completion("second answer")
        first["usage"] = {"prompt_tokens": 15, "completion_tokens": 4}
        second["usage"] = {"prompt_tokens": 25, "completion_tokens": 6}
        status, output, requests, _ = self.invoke("first\n/model model-after\nsecond\n/status\n/quit\n",
                                                 [first, second], ["--no-save"])
        self.assertEqual(status, 0)
        self.assertEqual(len(requests), 2)
        self.assertIn("模型: deepseek/model-after", output)
        self.assertIn("本会话累计 50 · 输入 40（含缓存 0+未知）· 输出 10", output)

    def test_read_only_rejects_stale_mutating_call_until_permissions_change(self):
        status, _, requests, _ = self.invoke(
            'inspect\n/permissions trust\nwrite\n/quit\n',
            [create_call('denied', 'denied.txt'), completion('permission needed'),
             create_call('allowed', 'allowed.txt'), completion('created')], ['--read-only', '--no-save'])
        self.assertEqual(status, 0)
        self.assertFalse((self.workspace / 'denied.txt').exists())
        self.assertTrue((self.workspace / 'allowed.txt').exists())
        result = next(m for m in requests[1]['messages'] if m['role'] == 'tool')
        self.assertEqual(json.loads(result['content'])['error_code'], 'PERMISSION_DENIED')


if __name__ == "__main__":
    unittest.main()
