"""Opt-in terminal clarification without API requests."""
import json
import unittest
from unittest.mock import patch

from miniagent.clarification import InvestigationTools, _question
from miniagent.storage import workspace_root
from tests import test_cli_interaction as cli
from tests.test_cli import completion


def proposal(text=None):
    return completion(json.dumps({"question": text}, ensure_ascii=False))


class ClarificationTests(unittest.TestCase):
    def setUp(self):
        self.case = cli.CLIInteractionTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.invoke = self.case.invoke

    def test_scoped_tools_and_runtime_denial(self):
        tools = InvestigationTools(self.case.workspace, None, None, str, lambda: "read-only")
        for name in ("run_command", "web_fetch", "read_history", "apply_patch", "create_file"):
            self.assertEqual(tools.execute(name, {})["error_code"], "PERMISSION_DENIED")
        self.assertEqual({t["function"]["name"] for t in tools.schemas}, InvestigationTools.allowed)
        tools.profile = {"tools": ["search_text", "create_file"]}
        self.assertEqual([t["function"]["name"] for t in tools.schemas], ["search_text"])

    def test_read_only_interview_then_normal_task(self):
        replies = [cli.create_call("a", "forbidden.txt"), proposal("Keep both?"),
                   cli.create_call("b", "created.txt"), completion("finished")]
        status, out, requests, _ = self.invoke("/clarify Save records\nYes\n/quit\n", replies,
                                                ["--trust", "--max-questions", "1"])
        self.assertEqual(status, 0, out)
        self.assertFalse((self.case.workspace / "forbidden.txt").exists())
        self.assertTrue((self.case.workspace / "created.txt").exists())
        self.assertIn("PERMISSION_DENIED", str(requests[1]["messages"]))
        final = requests[2]["messages"][-1]["content"]
        self.assertIn("Keep both?", final)
        self.assertIn('我的答复 1  "Yes"', final)
        self.assertNotIn("forbidden.txt", str(requests[2]))
        folder = workspace_root(self.case.workspace) / "sessions"
        self.assertEqual(len(list(folder.glob("*.json"))), 1)
        saved = json.loads(next(folder.glob("*.json")).read_bytes())
        self.assertEqual(saved["messages"][0]["content"], final)

    def test_cancel_aborts_before_implementation(self):
        for reply in ("/stop", ""):
            _, out, requests, _ = self.invoke(f"task\n{reply}\n/quit\n", [proposal("Proceed?")], ["--clarify"])
            self.assertEqual(len(requests), 1)
            self.assertIn("已取消", out)

    def test_only_next_new_task_and_early_stop(self):
        with patch("miniagent.cli.Terminal.ask", side_effect=AssertionError):
            _, _, requests, _ = self.invoke("/clarify\nfirst\nsecond\n/quit\n",
                                             [proposal(), completion(), completion()])
        self.assertEqual([r["messages"][-1]["content"] for r in requests[1:]], ["first", "second"])

    def test_one_correction_and_redacted_followup(self):
        replies = [completion("{}"), proposal("Which?"), proposal(), completion("done")]
        status, out, requests, _ = self.invoke("test-secret-key\n", replies, ["--clarify", "-p", "save"])
        self.assertEqual(status, 0, out)
        self.assertEqual(len(requests), 4)
        again = json.loads(requests[2]["messages"][-1]["content"])
        self.assertEqual(again["remaining"], 2)
        self.assertEqual(again["answers"][0][0], "Which?")
        self.assertNotIn("test-secret-key", str(requests) + out)

    def test_read_only_survives_handoff(self):
        replies = [proposal(), cli.create_call("a", "denied.txt"), completion()]
        _, _, requests, _ = self.invoke("", replies, ["--clarify", "--read-only", "-p", "save"])
        self.assertFalse((self.case.workspace / "denied.txt").exists())
        self.assertIn("PERMISSION_DENIED", str(requests[-1]))

    def test_invalid_replies_fail_closed(self):
        status, _, requests, _ = self.invoke("", [completion("oops"), completion("[]")],
                                             ["--clarify", "-p", "save"])
        self.assertEqual(status, 1)
        self.assertEqual(len(requests), 2)

    def test_question_validation(self):
        for text in ('{"question":false}', '{"question":" "}', '{"question":"Again?"}',
                     '{"question":null,"question":"draft"}', '{"question":null,"extra":0}',
                     json.dumps({"question": "a" * 601})):
            with self.assertRaises(ValueError):
                _question(text, [("again?", "yes")])
