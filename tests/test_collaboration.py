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
from miniagent.sessions import Session, validate_and_repair
from miniagent.tools import ToolRegistry
from tests.storage_case import StorageCase
from tests.test_core import ScriptedClient, call, completion
from tests.process_fixtures import python_commands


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

    def test_send_window_reopens_one_slot_at_a_time(self):
        inbox = self.agent([]).inbox
        inbox.start()
        self.addCleanup(inbox.finish)
        args = {'target': self.a.data['id'], 'message': 'update'}
        with patch('miniagent.mailbox.time.monotonic', return_value=100) as clock:
            self.assertFalse(self.tools.execute('send_message', dict(args, message=' '))['ok'])
            self.assertTrue(self.tools.execute('send_message', args)['ok'])
            clock.return_value = 160
            for _ in range(15):
                self.assertTrue(self.tools.execute('send_message', args)['ok'])
            clock.return_value = 699.9
            blocked = self.tools.execute('send_message', args)
            self.assertFalse(blocked['ok'])
            self.assertIn('1 秒后', str(blocked))
            clock.return_value = 700
            self.assertTrue(self.tools.execute('send_message', args)['ok'])
            self.assertFalse(self.tools.execute('send_message', args)['ok'])
        self.assertEqual(len(list(pending(self.a))), 17)

    def test_receive_window_defers_mail_until_next_safe_point_with_capacity(self):
        inbox = self.agent([]).inbox
        for i in range(17):
            send(self.a, self.b.data['id'], str(i))
        with patch('miniagent.mailbox.time.monotonic', return_value=100) as clock:
            for _ in range(4):
                self.assertTrue(inbox.drain())
            self.assertFalse(inbox.waiting())
            self.assertFalse(inbox.drain())
            self.assertEqual(len(list(pending(self.b))), 1)
            clock.return_value = 700
            self.assertTrue(inbox.waiting())
            self.assertTrue(inbox.drain())
        self.assertEqual(len({m['peer_id'] for m in self.b.messages if 'peer_id' in m}), 17)
        self.assertEqual(list(pending(self.b)), [])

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
        self.assertEqual(self.tools.schemas, [])
        self.tools.profile = None
        self.b.enabled = False
        self.assertFalse(self.tools.execute("list_sessions", {})["ok"])

    def test_working_peers_across_projects_and_remote_mailbox(self):
        from miniagent.presentation import ToolRecord, tool_fragments
        root = self.root.parent / 'other'
        root.mkdir()
        other = Session(root, 'custom', 'fake')
        self.addCleanup(other.close)
        other.append({'role': 'user', 'content': '跨目录测试'})
        remote = Collaboration(other, self.ui)
        remote.publish()
        local = Collaboration(self.a, self.ui)
        local.publish()
        result = self.tools.execute('list_sessions', {})
        self.assertEqual([row['workspace'] for row in result['sessions']], [str(self.root), str(root)])
        record = ToolRecord('list_sessions', {}, result)
        text = ''.join(part for _, part in tool_fragments(record))
        self.assertIn('跨目录测试', text)
        self.assertIn('other', text)
        self.assertIn(other.data['id'][-8:], text)
        self.assertIn(str(root), ''.join(part for _, part in tool_fragments(record, detailed=True)))
        args = dict(target=other.data['id'][-8:], message='coordination')
        queued = self.tools.execute('send_message', args)
        self.assertEqual(queued['status'], 'queued')
        self.assertEqual(next(pending(other))[1]['message'], 'coordination')
        self.assertFalse(list(pending(self.a)))
        self.assertIn('已投递', ''.join(s for _, s in tool_fragments(ToolRecord('send_message', args, queued))))
        remote.publish(running=False)
        local.publish(running=False)
        self.assertEqual(self.tools.execute('list_sessions', {})['sessions'], [])
        remote.publish()
        other.close()
        self.assertEqual(self.tools.execute('list_sessions', {})['sessions'], [])

    def test_remote_prefix_collision_does_not_deliver(self):
        root = self.root.parent / 'another'
        root.mkdir()
        other = Session(root, 'custom', 'fake')
        self.addCleanup(other.close)
        suffix = self.a.data['id'][-8:]
        other.data['id'] = 'other-' + suffix
        other.append({'role': 'user', 'content': 'remote'})
        with self.assertRaisesRegex(ValueError, '不唯一'):
            send(self.b, suffix, 'ambiguous')
        self.assertFalse(list(pending(other)))
        self.assertFalse(list(pending(self.a)))
        send(self.b, other.data['id'], 'exact')
        self.assertEqual(next(pending(other))[1]['message'], 'exact')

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

    def test_unattributed_external_change_after_read_is_not_published_as_our_edit(self):
        path = self.root / 'shared.txt'
        path.write_bytes(b'old')
        activity = self.tools.collaboration = Collaboration(self.b, self.ui)
        self.tools.execute('read_file', {'path': path.name})
        messages = []
        activity.check_files(self.tools._path, messages, lambda _: True)
        self.assertFalse(messages)
        path.write_bytes(b'new')
        os.utime(path, (100, 100))
        activity.check_files(self.tools._path, messages, lambda _: False)
        self.assertFalse(messages)
        for _ in range(2):
            activity.check_files(self.tools._path, messages, lambda _: True)
        self.assertEqual(len(messages), 1)
        self.assertIn('source unknown', messages[0]['content'])
        self.assertIn('shared.txt', messages[0]['content'])
        self.assertFalse(activity.edits)
        self.assertFalse(self.tools.changes.records)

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
        python_command = python_commands(self)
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

    def test_prefix_and_schemas_stay_immutable_across_peer_activity_and_messages(self):
        from miniagent.prompts import fixed_messages, instruction
        fixed = [{"role": "system", "content": instruction("instructions") + "\n\nWorkspace: example"}]
        agent = self.agent([completion(), completion(), completion()])
        agent.fixed = fixed
        self.assertTrue(agent.run("turn 1"))
        baseline_tools = agent.client.requests[0]["tools"]
        baseline_fixed = fixed_messages(fixed, self.tools)
        names = {item["function"]["name"] for item in baseline_tools}
        self.assertTrue({"list_sessions", "send_message", "read_history", "read_tool_result"}.issubset(names))

        # Mid-session peer edits and incoming peer messages must never mutate tools or system prefix.
        remote = ToolRegistry(self.root, None, lambda *args: True, str)
        remote.bind_session(self.a)
        remote.collaboration = Collaboration(self.a, self.ui)
        remote.collaboration.publish()
        self.assertTrue(remote.execute("write_file", {"path": "peer.py", "content": "1\n"})["ok"])
        self.assertTrue(agent.run("turn 2"))
        self.assertEqual(agent.client.requests[1]["tools"], baseline_tools)
        self.assertEqual(agent.client.requests[1]["messages"][:len(baseline_fixed)], baseline_fixed)
        self.assertIn("does not wake idle sessions", agent.client.requests[1]["messages"][-1]["content"].replace("do not", "does not"))

        send(self.a, self.b.data["id"], "hello from peer")
        self.assertTrue(agent.run("turn 3"))
        self.assertEqual(agent.client.requests[2]["tools"], baseline_tools)
        self.assertEqual(agent.client.requests[2]["messages"][:len(baseline_fixed)], baseline_fixed)
        self.assertEqual(fixed_messages(fixed, self.tools), baseline_fixed)

    def test_cross_turn_dedup_and_readable_notices(self):
        self.a.data["title"] = "排查neon模型效率并对比astra"
        remote = ToolRegistry(self.root, None, lambda *args: True, str)
        remote.bind_session(self.a)
        remote.collaboration = Collaboration(self.a, self.ui)
        remote.collaboration.publish()
        self.assertTrue(remote.execute("write_file", {"path": "pkg/a.py", "content": "1\n"})["ok"])
        self.assertTrue(remote.execute("write_file", {"path": "pkg/b.py", "content": "2\n"})["ok"])

        agent = self.agent([completion()])
        agent.run("turn 1")
        short_id = self.a.data["id"].rsplit("-", 1)[-1][:8]
        first_notice = self.ui.notice.call_args[0][0]
        self.assertIn("另一会话正在编辑：", first_notice)
        self.assertIn(short_id, first_notice)
        self.assertNotIn(self.a.data["id"], first_notice)
        self.assertIn("2 个文件", first_notice)
        self.assertIn("b.py", first_notice)
        self.assertNotIn("\n", first_notice)

        # Turn 2 without any new edit from peer: no repeat notice or payload.
        self.ui.notice.reset_mock()
        agent.client = ScriptedClient([completion()])
        agent.run("turn 2")
        self.ui.notice.assert_not_called()
        self.assertNotIn("workspace_notice", str(agent.client.requests[0]["messages"]))

        # Turn 3 after peer edits a new file: appended at tail of new turn.
        self.assertTrue(remote.execute("write_file", {"path": "pkg/c.py", "content": "3\n"})["ok"])
        agent.client = ScriptedClient([completion()])
        agent.run("turn 3")
        third_notice = self.ui.notice.call_args[0][0]
        self.assertIn("3 个文件", third_notice)
        self.assertIn("c.py", third_notice)
        self.assertIn("workspace_notice", agent.client.requests[0]["messages"][-1]["content"])

        # Mid-turn unrelated edit waits until next turn, while overlap fires immediately.
        self.ui.notice.reset_mock()
        def mid_turn_replies():
            self.assertTrue(remote.execute("write_file", {"path": "pkg/d.py", "content": "4\n"})["ok"])
            yield completion(None, [call("d", "{}", "list_directory")])
            yield completion(None, [call("r", '{"path":"pkg/a.py"}', "read_file")])
            yield completion()

        agent.client = ScriptedClient(mid_turn_replies())
        agent.run("turn 4")
        notices = [c[0][0] for c in self.ui.notice.call_args_list]
        self.assertEqual(len(notices), 1)
        self.assertIn("并发冲突提醒：", notices[0])
        self.assertIn("pkg/a.py", notices[0])
        self.assertIn("你本轮读过", notices[0])
        self.assertIn("另 3 个近期文件", notices[0])
        self.assertNotIn("workspace_notice", str(agent.client.requests[0]["messages"]))
        self.assertNotIn("workspace_notice", str(agent.client.requests[1]["messages"]))
        self.assertIn("workspace_notice", agent.client.requests[2]["messages"][-1]["content"])

        # Next turn does not re-announce d.py because the overlap notice already covered the latest watermark.
        self.ui.notice.reset_mock()
        agent.client = ScriptedClient([completion()])
        agent.run("turn 5")
        self.ui.notice.assert_not_called()

        # And when peer writes e.py after turn 5 starts, turn 6 appends it once at the tail.
        self.assertTrue(remote.execute("write_file", {"path": "pkg/e.py", "content": "5\n"})["ok"])
        agent.client = ScriptedClient([completion()])
        agent.run("turn 6")
        sixth_notice = self.ui.notice.call_args[0][0]
        self.assertIn("5 个文件", sixth_notice)
        self.assertIn("e.py", sixth_notice)
        self.assertIn("workspace_notice", agent.client.requests[0]["messages"][-1]["content"])

    def test_failed_budget_does_not_advance_notified_watermark(self):
        activity = Collaboration(self.a, self.ui)
        activity.observe("write_file", {}, [Mock(path="file.py", status="applied")])
        shared = {}
        first = Collaboration(self.b, self.ui, notified=shared)
        messages = []
        first.inject(messages, lambda _: False)
        self.assertEqual(shared, {})
        second = Collaboration(self.b, self.ui, notified=shared)
        second.inject(messages, lambda _: True)
        self.assertEqual(len(messages), 1)
        self.assertIn(self.a.data["id"], shared)
