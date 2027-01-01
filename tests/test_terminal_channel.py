"""Exercise real local IPC without requiring a physical console or a PTY."""
import os
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.keys import Keys

from miniagent import background, reattach
from miniagent.terminal_channel import LIMIT, Listener, connect
from miniagent.terminal_client import Console
from miniagent.terminal_link import TerminalLink
from tests.storage_case import StorageCase


DISPLAY = [[24, 80, True], "DEPTH_8_BIT", False]


class TerminalChannelTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.server = Listener()
        self.server.sock.settimeout(3)
        self.addCleanup(self.server.close)
        self.pool = ThreadPoolExecutor(2)
        self.addCleanup(self.pool.shutdown)

    def pair(self):
        pending = self.pool.submit(connect, self.server.address())
        peer = self.server.accept()
        self.addCleanup(peer.close)
        client = pending.result(5)
        self.addCleanup(client.close)
        return peer, client

    def test_wrong_capability_rejected_before_frames(self):
        port, _ = self.server.address()
        pending = self.pool.submit(connect, (port, "00" * 32))
        with self.assertRaises(EOFError):
            self.server.accept()
        with self.assertRaisesRegex(ValueError, "认证失败"):
            pending.result(5)

    def test_oversize_and_truncated_frames(self):
        for length, payload, error in [(LIMIT + 1, b"", ValueError), (10, b"x", EOFError)]:
            peer, client = self.pair()
            client.sock.sendall(struct.pack("!I", length) + payload)
            client.sock.shutdown(socket.SHUT_WR)
            with self.assertRaises(error):
                peer.receive()

    def test_keys_resize_render_and_close(self):
        peer, client = self.pair()
        link = TerminalLink(peer, DISPLAY)
        link.start()
        client.send("size", [30, 120, False])
        client.send("keys", [["中", "中"], ["，", "，"], ["。", "。"],
                             [Keys.BracketedPaste, "多行\n粘贴"], [Keys.ControlC, "\x03"]])
        client.send("result", 0)
        self.assertTrue(link.response.wait(3))
        self.assertEqual(link.output.get_size(), (30, 120))
        self.assertFalse(link.foreground)
        keys = link.input.read_keys()
        self.assertEqual([k.key for k in keys], ["中", "，", "。", Keys.BracketedPaste, Keys.ControlC])
        self.assertEqual(keys[3].data, "多行\n粘贴")
        link.output.write("流式显示")
        link.output.flush()
        self.assertEqual(client.receive(), ["draw", "流式显示"])
        pending = self.pool.submit(link.request, "shell", ["test"])
        self.assertEqual(client.receive(), ["shell", ["test"]])
        client.close()
        with self.assertRaises(EOFError):
            pending.result(3)

    def test_conflicting_permission_or_finished_action_stays_detached(self):
        action = threading.Event()
        ui = SimpleNamespace(detached=True, _cancel_event=action, _lock=threading.RLock(),
                             approval="ask", attachment=None)
        for mode in ("trust", "read-only", "ask"):
            if mode == "ask":
                action.set()
            result = self.pool.submit(reattach.accept, self.server, ui, action)
            peer = connect(self.server.address())
            self.addCleanup(peer.close)
            peer.send("resume", [mode, DISPLAY])
            self.assertFalse(result.result(4))
            self.assertTrue(ui.detached)
            self.assertIsNone(ui.attachment)

    def test_direct_switch_and_repeat_attachment_with_real_worker(self):
        from tests.test_reattach import WORKER
        # Run the same offline worker with no terminal handles on any OS.
        with patch.object(background, "WORKER", WORKER), patch.dict(
                os.environ, LOCALAPPDATA=os.environ["MINIAGENT_HOME"], XDG_CONFIG_HOME=os.environ["MINIAGENT_HOME"]):
            process, channel = background.spawn(["--ask"], self.server)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.kill)
        self.addCleanup(channel.close)
        channel.send("display", DISPLAY)

        def until(peer, text):
            data = ""
            deadline = time.monotonic() + 6
            # The handshake's shorter socket timeout is not the render deadline.
            previous = peer.sock.gettimeout()
            try:
                while text not in data:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    peer.sock.settimeout(remaining)
                    kind, value = peer.receive()
                    self.assertEqual(kind, "draw")
                    data += value
            finally:
                peer.sock.settimeout(previous)
            self.assertIn(text, data)

        until(channel, "STARTED")
        worker_pids = []
        # On Windows inside a venv, sys.executable is a launcher stub whose PID is the worker's parent PID.
        direct_pid = os.name != "nt" or sys.prefix == sys.base_prefix
        for _ in range(2):
            channel.send("keys", [[Keys.ControlC, "\x03"]])
            until(channel, "后台运行")
            channel.send("keys", [[Keys.Down, "\x1b[B"], [Keys.Enter, "\r"]])
            while True:
                kind, value = channel.receive()
                if kind == "background":
                    break
            pid, identifier = value
            self.assertIsInstance(pid, int)
            self.assertGreater(pid, 0)
            self.assertNotEqual(pid, os.getpid())
            if direct_pid:
                self.assertEqual(pid, process.pid)
            worker_pids.append(pid)
            session = SimpleNamespace(workspace=Path.cwd(), data={"id": identifier})
            address = reattach._address(session)
            channel = connect(address)
            self.addCleanup(channel.close)
            channel.send("resume", ["ask", DISPLAY])
            self.assertEqual(channel.receive(), ["ready", None])
            until(channel, "已接回后台任务")
        self.assertEqual(worker_pids[0], worker_pids[1])
        channel.send("keys", [[c, c] for c in "more"] + [[Keys.Enter, "\r"]])
        until(channel, "APPROVE-MOCK")
        channel.send("keys", [["y", "y"]])
        until(channel, "RECEIVED")
        channel.send("keys", [[c, c] for c in "finish"] + [[Keys.Enter, "\r"]])
        until(channel, "FINISHED")
        channel.send("keys", [[c, c] for c in "/exit"] + [[Keys.Enter, "\r"]])
        self.assertEqual(process.wait(5), 0)
        self.assertFalse(background._marker(session).exists())
        self.assertFalse(list(background._marker(session).parent.glob("*.terminal")))

    def test_foreground_shell_rejects_other_commands(self):
        with patch("miniagent.terminal_client.create_input"), patch("miniagent.terminal_client.create_output"):
            console = Console(Path.cwd())
        with patch("miniagent.local_shell._run") as run:
            self.assertIsInstance(console.shell(["not-the-local-shell", "command"]), str)
            run.assert_not_called()
