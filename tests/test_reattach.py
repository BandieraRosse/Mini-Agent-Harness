"""Run a real detached worker on successive independent Linux terminals."""
import os
import select
import subprocess
import sys
import time
import unittest

from miniagent import reattach
from tests.storage_case import StorageCase


WORKER = """
import os, sys, time
from miniagent.cli import main, Application

def simulate(self):
    self.configure_terminal()
    self.session.append(dict(role="user", content="mock task"))
    def action():
        self.ui.notice("STARTED")
        while not self.ui.has_pending_inputs():
            self.ui.check_cancelled()
            time.sleep(.02)
        self.ui.notice("RECEIVED " + self.ui.take_pending_inputs()[0])
    self.ui.run_action(action, allow_input=True)
    if not self.ui.detached:
        assert self.ui.read() == "finish"
        self.ui.notice("FINISHED")

Application.start_terminal = simulate
from miniagent.background import detach
with os.fdopen(int(sys.argv[1]), 'wb', buffering=0) as writer:
    sys.exit(main(["--no-update-check"], release=lambda identifier: detach(writer, identifier)))
"""


@unittest.skipUnless(reattach.supported(), "Linux peer credentials and fd passing")
class ReattachTests(StorageCase):
    def spawn(self, *args, pass_fds=()):
        import pty
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            process = subprocess.Popen([sys.executable, *args], stdin=slave, stdout=slave, stderr=slave,
                                       pass_fds=pass_fds, env=dict(os.environ, XDG_CONFIG_HOME=os.environ["MINIAGENT_HOME"],
                                                                  TERM="xterm", PROMPT_TOOLKIT_NO_CPR="1"))
        finally:
            os.close(slave)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.kill)
        return process, master

    def until(self, fd, expected):
        data = b""
        end = time.monotonic() + 5
        while expected.encode() not in data:
            if not select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
                self.fail(f"missing {expected}: {data[-500:]!r}")
            data += os.read(fd, 65536)

    def detach(self, fd):
        os.write(fd, b"\x03")
        self.until(fd, "后台运行")
        os.write(fd, b"\x1b[B\r")
        self.until(fd, "任务已转入后台")

    def test_same_action_across_two_detaches(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        try:
            worker, first = self.spawn("-c", WORKER, str(writer), pass_fds=(writer,))
        finally:
            os.close(writer)
        self.until(first, "STARTED")
        self.detach(first)
        self.assertTrue(select.select([reader], [], [], 3)[0])
        self.assertEqual(os.read(reader, 1), b"1")
        for repeat in (True, False):
            options = ["--resume"] if repeat else ["--provider", "deepseek"]
            client, fd = self.spawn("-m", "miniagent", "--no-update-check", *options)
            if not repeat:
                self.until(fd, "等待输入")
                os.write(fd, b"/resume latest\r")
            self.until(fd, "已接回后台任务")
            self.assertIsNone(worker.poll())
            if repeat:
                self.detach(fd)
            else:
                os.write(fd, b"more\r")
                self.until(fd, "RECEIVED")
                os.write(fd, b"finish\r")
                self.until(fd, "FINISHED")
            self.assertEqual(client.wait(5), 0)
        self.assertEqual(worker.wait(5), 0)
