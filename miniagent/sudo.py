"""Linux sudo authorization. Only sudo reads the physical terminal."""
import asyncio
from contextlib import contextmanager
import math
import os
import re
import subprocess
import sys
import threading
import time

from .lifecycle import foreground_terminal

SUDO = "/usr/bin/sudo"
LIFETIME = 30 * 60


@contextmanager
def password_terminal():
    import termios

    if not foreground_terminal():
        raise ValueError("sudo 需要前台终端。")
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    hidden = original.copy()
    hidden[3] &= ~(termios.ECHO | termios.ECHONL | termios.ISIG)
    termios.tcsetattr(fd, termios.TCSAFLUSH, hidden)
    try:
        print("MiniAgent · 授权 root Shell（trust 模式不逐条确认）。仅在 sudo 提示时输入密码，Ctrl+D 取消。", flush=True)
        yield os.ttyname(fd)
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, original)


def authenticate(path):
    # Keep the same parent and session for validation, refresh, launch and revoke.
    # Pass the device directly, never a pipe carrying keystrokes or passwords.
    if not re.fullmatch(r"/dev/(?:pts/[0-9]+|tty[0-9]+)", path):
        raise ValueError("需要 Linux 控制台或伪终端。")
    with open(os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NOFOLLOW), "r+b", buffering=0) as tty:
        if not tty.isatty() or os.fstat(tty.fileno()).st_uid != os.getuid():
            raise ValueError("终端不属于当前用户。")
        try:
            return subprocess.run([SUDO, "-S", "-v"], stdin=tty, stdout=tty, stderr=tty,
                                  timeout=90).returncode == 0
        except subprocess.TimeoutExpired:
            return False


async def _handoff(link):
    from prompt_toolkit.application import in_terminal

    async with in_terminal():
        if not link:
            with password_terminal() as path:
                return authenticate(path)
        path = link.request("sudo", None)
        if not path:
            return False
        try:
            return authenticate(path)
        finally:
            link.request("sudo_done", None)


def _verify(ui):
    if not ui.editor:
        with password_terminal() as path:
            return authenticate(path)
    terminal = ui.editor.app
    future = terminal.context.copy().run(
        asyncio.run_coroutine_threadsafe, _handoff(ui.attachment), terminal.loop)
    while True:
        try:
            return future.result()
        except KeyboardInterrupt:
            if future.done():
                raise


def _root_args(command, timeout):
    return [SUDO, "-n", "-u", "root", "--", "/usr/bin/timeout", "-k", "2",
            str(timeout), "/bin/sh", "-c", command]


def _timestamp(option):
    try:
        options = dict(stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        result = subprocess.run([SUDO, "-n", option], stdout=subprocess.DEVNULL, **options)
        if option != "-v" or result.returncode == 0:
            return result.returncode == 0
        # Mixed PASSWD/NOPASSWD rules can require a password for validation
        # but allow the real command. Only probe after explicit /sudo verification.
        probe = subprocess.run(_root_args("/usr/bin/id -u", 2), stdout=subprocess.PIPE, **options)
        return probe.returncode == 0 and probe.stdout.strip() == b"0"
    except (OSError, subprocess.TimeoutExpired):
        return False


class SudoGrant:
    """One non-persistent grant per process manager, never a root daemon."""

    def __init__(self):
        self.lock = threading.RLock()
        self.deadline = 0
        self.once = False
        self.timer = None
        self.generation = 0

    @property
    def label(self):
        seconds = math.ceil(self.deadline - time.monotonic())
        if seconds <= 0:
            return ""
        return f"sudo{'×1' if self.once else ''} {seconds // 60:02}:{seconds % 60:02}"

    def revoke(self):
        with self.lock:
            self.generation += 1
            if self.timer:
                self.timer.cancel()
                self.timer = None
            if self.deadline:
                self.deadline = 0
                _timestamp("-k")

    def enable(self, once):
        with self.lock:
            self.once = once
            self.deadline = time.monotonic() + LIFETIME
            self._schedule()

    def _schedule(self):
        delay = min(240, max(0, self.deadline - time.monotonic()))
        self.timer = threading.Timer(delay, self._refresh)
        self.timer.daemon = True
        self.timer.start()

    def _refresh(self):
        with self.lock:
            if self.timer is not threading.current_thread():
                return
            if self.label and _timestamp("-v"):
                self._schedule()
            else:
                self.revoke()

    def launch(self, command, timeout, **options):
        with self.lock:
            if not self.label or not _timestamp("-v") or not self.label:
                self.revoke()
                raise PermissionError("sudo authorization unavailable. Ask the user to run /sudo.")
            # A root-side watchdog also bounds execution if the manager disappears.
            args = _root_args(command, timeout)
            # Separate process group without changing sudo's timestamp session.
            if sys.version_info >= (3, 11):
                options["process_group"] = 0
            else:
                # Python 3.10: avoid preexec_fn in the threaded manager.
                setup = "import os,sys; os.setpgrp(); os.execv(sys.argv[1],sys.argv[1:])"
                args = [sys.executable, "-I", "-S", "-c", setup, *args]
            process = subprocess.Popen(args, **options)
            if self.once:
                # Do not invalidate the timestamp before sudo has checked it.
                self.deadline = 0
                self.timer.cancel()
                self.timer = None
                threading.Thread(target=self._finish_once, args=(process,), daemon=True).start()
            return process

    def _finish_once(self, process):
        process.wait()
        with self.lock:
            if not self.deadline:
                _timestamp("-k")


def supported():
    return sys.platform.startswith("linux") and os.access(SUDO, os.X_OK)


def _authorize(ui, grant, once, verified):
    if not verified:
        raise ValueError("sudo 验证失败、超时或已取消。")
    if not _timestamp("-v"):
        _timestamp("-k")
        raise ValueError("sudo 验证已通过，但复用检查和非交互 root 身份检查均失败。请检查 sudo 策略。")
    grant.enable(once)
    ui.notice(f"{grant.label} · 当前会话已授权 root 命令，/sudo off 撤销。")


async def _running_authorize(ui, grant, once, action, generation):
    # Already on the UI loop: waiting on _verify's thread-safe future would deadlock.
    try:
        if (ui._cancel_event is not action or ui._stopping or ui.detached or ui._approval is not None
                or grant.generation != generation):
            return
        verified = await _handoff(ui.attachment)
        with ui._lock:
            if (ui._cancel_event is not action or ui._stopping or ui.detached
                    or ui.sudo is not grant or grant.generation != generation or ui.approval == 'read-only'):
                if verified:
                    _timestamp('-k')
                raise ValueError('任务或权限已变化，本次 sudo 授权未生效。')
            _authorize(ui, grant, once, verified)
    except (OSError, ValueError, RuntimeError, EOFError) as error:
        ui.error(str(error))


def sudo_command(app, argument, *, running=False):
    ui, grant = app.ui, app.processes.sudo
    if argument == "off":
        grant.revoke()
        ui.notice("sudo 授权已关闭。已启动的命令不受影响。")
        return
    if argument == "status":
        ui.notice(grant.label or "sudo 未授权或已过期。")
        return
    if argument not in ("", "once"):
        raise ValueError("用法：/sudo [once|status|off]，不要在聊天框中输入密码。")
    if not supported():
        raise ValueError("需要 Linux 和 /usr/bin/sudo。")
    if ui.approval == "read-only" or not ui.tty or ui.detached:
        raise ValueError("sudo 需要可写的交互终端。")
    grant.revoke()
    if running:
        request = _running_authorize(ui, grant, argument == 'once', ui._cancel_event, grant.generation)
        ui._app.create_background_task(request)
    else:
        _authorize(ui, grant, argument == 'once', _verify(ui))
