import multiprocessing
import os
from pathlib import Path
import tempfile
from tests.storage_case import StorageCase
from unittest.mock import patch

from miniagent.locks import acquire_lock
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry


def hold_session(workspace, send, release):
    session = Session(workspace, "deepseek", "test")
    session.append({"role": "user", "content": "first"})
    session.append({"role": "user", "content": "journal"})
    send.send(session.data["id"])
    release.recv()
    session.close()


def update_file(workspace, send, release):
    registry = ToolRegistry(workspace, None, lambda *_: True, str)
    replace = os.replace

    def paused_replace(source, target):
        send.send("ready to publish")
        release.recv()
        replace(source, target)

    with patch("miniagent.tools.files.os.replace", paused_replace):
        result = registry.execute("edit_file", dict(path="代码.txt", edits=[{"old_text": "a=0", "new_text": "a=1"}]))
    send.send(result)


class WriterLockTests(StorageCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = (Path(temp.name) / "并行 工作区").resolve()
        self.workspace.mkdir()

    def worker(self, target):
        ctx = multiprocessing.get_context("spawn")
        receive, child_send = ctx.Pipe(duplex=False)
        child_receive, release = ctx.Pipe(duplex=False)
        process = ctx.Process(target=target, args=(self.workspace, child_send, child_receive))
        process.start()
        child_receive.close()
        child_send.close()

        def cleanup():
            if process.is_alive():
                process.terminate()
            process.join(10)
            process.close()
            receive.close()
            release.close()

        self.addCleanup(cleanup)
        return process, receive, release

    def receive(self, pipe):
        self.assertTrue(pipe.poll(15), "worker timed out")
        return pipe.recv()

    def test_session_busy_until_owner_is_terminated(self):
        process, receive, _ = self.worker(hold_session)
        identifier = self.receive(receive)
        other = Session(self.workspace, "deepseek", "test")
        self.addCleanup(other.close)
        other.append({"role": "user", "content": "independent history"})
        other_id = other.data["id"]
        with self.assertRaisesRegex(ValueError, identifier):
            other.load(identifier)
        self.assertEqual(other.data["id"], other_id)
        process.terminate()
        process.join(10)
        self.assertFalse(process.is_alive())
        other.load(identifier)
        self.assertEqual([m["content"] for m in other.messages], ["first", "journal"])
        reopened = Session(self.workspace, "deepseek", "test").load(other_id)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.messages[0]["content"], "independent history")

    def test_overlapping_edits_report_conflict_then_preserve_both_edits_on_retry(self):
        target = self.workspace / "代码.txt"
        target.write_bytes(b"a=0\r\nb=0\r\n")
        process, receive, release = self.worker(update_file)
        self.assertEqual(self.receive(receive), "ready to publish")

        def finish_first_edit(_delay):
            # Release the winner only once the second writer actually contends.
            release.send(True)
            self.assertTrue(self.receive(receive)["ok"])
            process.join(10)
            self.assertEqual(process.exitcode, 0)

        registry = ToolRegistry(self.workspace, None, lambda *_: True, str)
        args = dict(path=target.name, edits=[{"old_text": "b=0", "new_text": "b=1"}])
        with patch("miniagent.locks.time.sleep", side_effect=finish_first_edit) as wait:
            conflict = registry.execute("edit_file", args)
        wait.assert_called_once()
        self.assertEqual(conflict["error_code"], "EDIT_CONFLICT", conflict)
        self.assertIn(target.name, conflict["error"])
        self.assertTrue(registry.execute("edit_file", args)["ok"])
        self.assertEqual(target.read_bytes(), b"a=1\r\nb=1\r\n")

    def test_cancel_while_create_is_waiting_leaves_no_file(self):
        registry = ToolRegistry(self.workspace, None, lambda *_: True, str)
        with acquire_lock(self.workspace, "workspace.lock"):
            with patch("miniagent.locks.time.sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                registry.execute("write_file", {"path": "new.txt", "content": "new"})
        self.assertFalse((self.workspace / "new.txt").exists())
        self.assertTrue(registry.execute("write_file", {"path": "new.txt", "content": "new"})["ok"])
