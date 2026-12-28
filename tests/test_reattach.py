"""Run a real detached worker on successive independent POSIX terminals."""
import os
import select
import subprocess
import sys
import time
import unittest

from tests.storage_case import StorageCase


WORKER = """
import sys, time
from miniagent.cli import Application

def simulate(self):
    self.configure_terminal()
    self.session.append(dict(role="user", content="mock task"))
    def action():
        self.ui.notice("STARTED")
        deadline = time.monotonic() + 20
        while not self.ui.has_pending_inputs() and time.monotonic() < deadline:
            self.ui.check_cancelled()
            time.sleep(.02)
        assert self.ui.take_pending_inputs() == ["more"]
        assert self.ui.approve("shell", "APPROVE-MOCK")
        self.ui.notice("RECEIVED")
    self.ui.run_action(action, allow_input=True)
    if not self.ui.detached:
        assert self.ui.read() == "finish"
        self.ui.notice("FINISHED")
        assert self.ui.read() == "/exit"
    return 0

Application.start_terminal = simulate
from miniagent.background import worker
sys.argv.pop(1)
sys.exit(worker())
"""


@unittest.skipUnless(os.name == "posix", "PTY integration")
class ReattachTests(StorageCase):
    def spawn(self, *args):
        import pty
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            process = subprocess.Popen([sys.executable, *args], stdin=slave, stdout=slave, stderr=slave,
                                       env=dict(os.environ, XDG_CONFIG_HOME=os.environ["MINIAGENT_HOME"],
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

    def simulated(self, *options):
        script = (f"from miniagent import background; background.WORKER={WORKER!r}; "
                  f"raise SystemExit(background.launch({['--ask', *options]!r}, '.'))")
        launcher, first = self.spawn("-c", script)
        self.until(first, "STARTED")
        return launcher, first

    def finish(self, fd):
        os.write(fd, b"more\r")
        self.until(fd, "APPROVE-MOCK")
        os.write(fd, b"y")
        self.until(fd, "RECEIVED")
        os.write(fd, b"finish\r")
        self.until(fd, "FINISHED")
        os.write(fd, b"/exit\r")

    def test_same_action_across_two_detaches(self):
        launcher, first = self.simulated()
        self.detach(first)
        self.assertEqual(launcher.wait(5), 0)
        for repeat in (True, False):
            options = ["--resume"] if repeat else ["--provider", "deepseek"]
            client, fd = self.spawn("-m", "miniagent", "--no-update-check", *options)
            if not repeat:
                self.until(fd, "等待输入")
                os.write(fd, b"/resume latest\r")
            self.until(fd, "已接回后台任务")
            if repeat:
                self.detach(fd)
            else:
                self.finish(fd)
            self.assertEqual(client.wait(5), 0)

    def test_hangup_background_can_resume(self):
        launcher, _ = self.simulated("--disconnect", "background")
        launcher.kill()
        launcher.wait(5)
        client, fd = self.spawn("-m", "miniagent", "--no-update-check", "--resume")
        self.until(fd, "已接回后台任务")
        self.finish(fd)
        self.assertEqual(client.wait(5), 0)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux terminal handoff")
    def test_sudo_terminal_handoff(self):
        self.sudo_handoff(False)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux terminal handoff")
    def test_running_sudo_terminal_handoff(self):
        self.sudo_handoff(True)

    def sudo_handoff(self, running):
        worker = WORKER.replace("    self.configure_terminal()", f"""
    from miniagent import sudo
    def fake(path):
        with open(path, "r+b", buffering=0) as tty:
            tty.write(b"AUTHENTICATE")
            return tty.readline().strip() == b"test"
    sudo.authenticate = fake
    sudo._timestamp = lambda option: True
    sudo.SUDO = "/bin/true"
    self.configure_terminal()
    self.initialize(True)
    def action():
        self.ui.notice("READY")
        deadline = time.monotonic() + 10
        while not self.processes.sudo.label and time.monotonic() < deadline:
            self.ui.check_cancelled()
            time.sleep(.02)
        assert not self.ui.has_pending_inputs()
    if {running}:
        self.ui.run_action(action, allow_input=True)
    else:
        self.ui.notice("READY")
        assert self.ui.read() == "/sudo"
        self.handle_input("/sudo")
    assert self.processes.sudo.label
    self.ui.notice("AUTHORIZED")
    assert self.ui.read() == "/sudo off"
    self.handle_input("/sudo off")
    assert not self.processes.sudo.label
    self.ui.notice("REVOKED")
    return 0""")
        script = (f"from miniagent import background; background.WORKER={worker!r}; "
                  "raise SystemExit(background.launch(['--ask'], '.'))")
        client, fd = self.spawn("-c", script)
        self.until(fd, "READY")
        os.write(fd, b"/sudo\r")
        self.until(fd, "AUTHENTICATE")
        os.write(fd, b"test\r")
        self.until(fd, "AUTHORIZED")
        os.write(fd, b"/sudo off\r")
        self.assertEqual(client.wait(5), 0)
