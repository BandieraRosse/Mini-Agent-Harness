"""Real workspace locks, offline delivery and transient request notices."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch

from miniagent import commands
from miniagent.collaboration import Collaboration
from miniagent.core import Agent
from miniagent.mailbox import pending, restored, send
from miniagent.processes import ProcessManager
from miniagent.prompts import active_instructions, instruction
from miniagent.sessions import Session, validate_and_repair
from miniagent.tools import ToolRegistry
from tests.storage_case import StorageCase
from tests.test_core import ScriptedClient, call, completion
from tests.test_processes import python_command


class CollaborationTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.root = Path(os.environ["MINIAGENT_HOME"]) / "project"
        self.root.mkdir()
        self.a = self.session()
        self.b = self.session()
        self.ui = Mock(take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))
        manager = Mock(completion_blockers=Mock(return_value=[]), cancel_event=None)
        self.tools = ToolRegistry(self.root, manager, lambda *args: True, str)
        self.tools.bind_session(self.b)

    def session(self):
        session = Session(self.root, "custom", "fake")
        self.addCleanup(session.close)
        session.append({"role": "user", "content": "测试"})
        return session

    def agent(self, replies):
        return Agent(ScriptedClient(replies), self.b, self.tools, [], self.ui)

    def test_delivery_after_tool_group_and_during_final(self):
        def replies():
            send(self.a, self.b.data["id"], "/exit")
            yield completion(None, [call(str(i), "{}", "list_directory") for i in range(2)])
            send(self.a, self.b.data["id"], "check again")
            yield completion()
            yield completion()

        agent = self.agent(replies())
        self.assertTrue(agent.run("start"))
        first, second, last = agent.client.requests
        self.assertNotIn("/exit", str(first["messages"]))
        self.assertEqual([r["role"] for r in second["messages"][-4:]], ["assistant", "tool", "tool", "user"])
        self.assertIn("/exit", second["messages"][-1]["content"])
        self.assertIn("check again", last["messages"][-1]["content"])
        self.assertNotIn("peer_id", str(last["messages"]))
        self.ui.user.assert_called_once_with("start")
        validate_and_repair(self.b.messages)
        self.assertEqual(list(pending(self.b)), [])

    def test_cross_process_and_crash_after_append(self):
        script = """
import sys
from miniagent.sessions import Session
from miniagent.mailbox import send
s = Session(sys.argv[1], 'test', 'test')
s.append({'role':'user','content':'hi'})
send(s, sys.argv[2], 'hold off')
s.close()
"""
        subprocess.run([sys.executable, "-c", script, str(self.root), self.b.data["id"]], check=True, timeout=15)
        path, _ = next(pending(self.b))
        data = path.read_bytes()
        agent = self.agent([])
        agent.inbox.preview()
        agent.inbox.next_preview = 0
        agent.inbox.preview()
        self.ui.notice.assert_called_once()
        self.assertTrue(agent.inbox.waiting())
        self.assertTrue(agent.inbox.drain())
        self.ui.notice.assert_called_once()
        path.write_bytes(data)
        self.b.close()
        session = Session(self.root, "custom", "fake")
        self.addCleanup(session.close)
        session.load(self.b.data["id"])
        fresh = Agent(ScriptedClient([]), session, self.tools, [], self.ui)
        self.assertFalse(fresh.inbox.drain())
        self.assertEqual(sum("peer_id" in m for m in session.messages), 1)
        self.assertIn("✉ 来自", restored(session.messages[-1]["content"]))
        self.assertFalse(path.exists())

    def test_permissions_redaction_and_scoping(self):
        self.b.redact.add("private-value")
        args = {"target": self.a.data["id"], "message": "private-value"}
        for invalid in ("latest", "../other", self.b.data["id"]):
            self.assertFalse(self.tools.execute("send_message", dict(args, target=invalid))["ok"])
        self.assertFalse(self.tools.execute("send_message", dict(args, message="  "))["ok"])
        self.assertEqual(self.tools.execute("send_message", args)["status"], "queued")
        self.assertNotIn("private-value", str(list(pending(self.a))))
        self.tools.permission_mode = lambda: "read-only"
        self.assertFalse(self.tools.execute("send_message", args)["ok"])
        self.tools.profile = {"tools": []}
        self.assertFalse(self.tools.execute("list_sessions", {})["ok"])
        fixed = [{"role": "system", "content": instruction("instructions")}]
        self.assertNotIn("Session collaboration", active_instructions(fixed, self.tools.schemas)[0]["content"])
        self.tools.profile = None
        self.b.enabled = False
        self.assertFalse(self.tools.execute("list_sessions", {})["ok"])

    def test_cli_send_and_offline_delivery(self):
        with patch("miniagent.config.user_directory", return_value=self.root / "profile"):
            app = self.terminal_app(self.root)
        self.a.close()
        commands.dispatch(app, f"/send {self.a.data['id']} 你好 世界")
        self.assertEqual(next(pending(self.a))[1]["message"], "你好 世界")
        app.manager.delete(self.a.data["id"])
        self.assertFalse(list(pending(self.a)))

    def test_editor_evidence_one_request_only_and_stale_read(self):
        remote = ToolRegistry(self.root, None, lambda *args: True, str)
        remote.bind_session(self.a)
        activity = remote.collaboration = Collaboration(self.a, self.ui)
        activity.publish()
        self.assertEqual(self.tools.execute("list_sessions", {})["sessions"][0]["id"], self.a.data["id"])
        self.assertTrue(remote.execute("write_file", {"path": "a.py", "content": "a = 1\n"})["ok"])

        def replies():
            yield completion(None, [call("d", "{}", "list_directory")])
            yield completion(None, [call("r", '{"path":"a.py"}', "read_file")])
            self.assertTrue(remote.execute("edit_file", {"path": "a.py", "edits": [{"old_text": "1", "new_text": "2"}]})["ok"])
            yield completion(None, [call("d2", "{}", "list_directory")])
            yield completion()

        agent = self.agent(replies())
        agent.run("review")
        requests = [str(r["messages"]) for r in agent.client.requests]
        self.assertIn("workspace_notice", requests[0])
        self.assertNotIn("workspace_notice", requests[1])
        self.assertIn("recently read here", requests[2])
        self.assertIn("changed since read", requests[3])
        self.assertNotIn("workspace_notice", json.dumps(self.b.messages))
        self.a.close()
        self.assertEqual(self.tools.execute("list_sessions", {})["sessions"], [])

    def test_overlap_and_conflict_evidence(self):
        one, two = Collaboration(self.a, self.ui), Collaboration(self.b, self.ui)
        change = Mock(path="test.py", status="applied")
        one.observe("edit_file", {}, [change])
        two.observe("edit_file", {}, [change])
        result = {"error_code": "EDIT_CONFLICT"}
        two.observe("edit_file", result, [Mock(path="test.py", status="unconfirmed")])
        self.assertEqual(result["recent_editors"], [self.a.data["id"]])
        messages = []
        two.inject(messages, lambda _: True)
        two.inject(messages, lambda _: True)
        self.assertEqual(len(messages), 1)
        self.assertIn("both edited", messages[0]["content"])

    def test_real_conflict_and_declined_edit(self):
        remote = ToolRegistry(self.root, None, lambda *args: True, str)
        remote.bind_session(self.a)
        remote.collaboration = Collaboration(self.a, self.ui)
        self.tools.collaboration = Collaboration(self.b, self.ui)
        remote.execute("write_file", {"path": "shared", "content": "before"})
        edit = {"path": "shared", "edits": [{"old_text": "before", "new_text": "mine"}]}
        peer_edit = {"path": "shared", "edits": [{"old_text": "before", "new_text": "peer"}]}
        self.tools.approve = lambda *args: remote.execute("edit_file", peer_edit)["ok"]
        for _ in range(2):  # File changed during approval; stale old_text on second attempt.
            failure = self.tools.execute("edit_file", edit)
            self.assertEqual(failure["error_code"], "EDIT_CONFLICT")
            self.assertEqual(failure["recent_editors"], [self.a.data["id"]])
        self.tools.approve = lambda *args: False
        self.tools.execute("edit_file", {"path": "shared", "edits": [{"old_text": "peer", "new_text": "mine"}]})
        self.assertFalse(self.tools.collaboration.edits)
        self.assertEqual((self.root / "shared").read_bytes(), b"peer")

    def test_message_wakes_wait_without_cancelling(self):
        manager = self.tools.process_manager = ProcessManager(self.root, lambda *args: True, str)
        self.addCleanup(manager.close)
        started = manager.run(python_command("import time; time.sleep(10)"), background=True)
        args = json.dumps({"job_id": started["job_id"]})
        agent = self.agent([completion(None, [call("poll", args, "poll_command")]),
                            completion(None, [call("cancel", args, "cancel_command")]), completion()])
        def arrive():
            self.ui.has_pending_inputs.side_effect = None
            send(self.a, self.b.data["id"], "report status")
            return False
        self.ui.has_pending_inputs.side_effect = arrive
        self.assertTrue(agent.run("wait", interactive=True))
        tool, followup = agent.client.requests[1]["messages"][-2:]
        self.assertFalse(json.loads(tool["content"])["complete"])
        self.assertIn("report status", followup["content"])

    def test_viewer_preview_and_budget(self):
        send(self.a, self.b.data["id"], "hello")
        agent = self.agent([])
        self.b.viewer = True
        agent.inbox.preview()
        self.assertIn("✉ 1", agent.inbox.status)
        self.assertFalse(agent.inbox.drain())
        self.b.viewer = False
        self.assertTrue(agent.inbox.drain())
        activity = Collaboration(self.a, self.ui)
        activity.observe("write_file", {}, [Mock(path="file", status="applied")])
        receiver = Collaboration(self.b, self.ui)
        messages = []
        receiver.inject(messages, lambda _: False)
        self.assertEqual(messages, [])
        receiver.inject(messages, lambda _: True)
        self.assertEqual(len(messages), 1)

    def test_ambient_peer_mid_session_does_not_mutate_schemas(self):
        # After a session already has billed prompt tokens, an ambient peer opening
        # in the same workspace must not mutate tool schemas mid-session.
        self.b.data["usage"] = {"prompt": 12000}
        self.tools._collaboration_exposed = False
        activity = Collaboration(self.a, self.ui)
        activity.observe("write_file", {}, [Mock(path="file", status="applied")])
        self.assertFalse(self.tools.messaging_exposed())
        # Receiving an actual peer message in session history still exposes reply tools.
        self.b.messages.append({"role": "user", "content": "hi", "peer_id": self.a.data["id"]})
        self.assertTrue(self.tools.messaging_exposed())
