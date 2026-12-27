"""Local terminal activity and bounded session diagnostics."""
import json
import math
import os
import signal
import sys
import threading
from datetime import datetime, timezone
from time import monotonic

from . import __version__
from .locks import acquire_lock
from .storage import checked, workspace_root


def finish_output():
    """Avoid a second failing flush at interpreter exit after loss of the tty."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except OSError:
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), stream.fileno())


def ssh_terminal():
    return any(os.environ.get(k) for k in ("SSH_TTY", "SSH_CONNECTION", "SSH_CLIENT"))


def ssh_keys():
    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
    from prompt_toolkit.keys import Keys
    for number, key in ((5, Keys.PageUp), (6, Keys.PageDown)):
        ANSI_SEQUENCES.setdefault(f"\x1b[{number};1~", key)
        for event in (1, 2):
            ANSI_SEQUENCES.setdefault(f"\x1b[{number};1:{event}~", key)
        ANSI_SEQUENCES.setdefault(f"\x1b[{number};1:3~", Keys.Ignore)


def foreground_terminal():
    try:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            return False
        if hasattr(os, "tcgetpgrp"):
            return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except (OSError, ValueError):
        pass  # Some terminal hosts expose a tty without POSIX job control.
    return True


def log_event(session, event, **fields):
    if not session.enabled:
        return
    try:
        with acquire_lock(session.workspace, "lifecycle.lock"):
            path = checked(workspace_root(session.workspace) / "logs" / "lifecycle.jsonl")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
                return
            if path.exists() and path.stat().st_size >= 5 * 1024 * 1024:
                for index in (2, 1, 0):
                    old = checked(path.with_suffix(f".jsonl.{index}")) if index else path
                    if old.exists():
                        old.replace(checked(path.with_suffix(f".jsonl.{index+1}")))
            record = dict(time=datetime.now(timezone.utc).isoformat(), event=event, session=session.data["id"] if session.messages else None,
                          pid=os.getpid(), viewer=session.viewer, agent_version=__version__, **fields)
            fd = os.open(path, os.O_APPEND | os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(record) + "\n")
    except (OSError, RuntimeError, ValueError):
        pass  # Diagnostics must never prevent saving a conversation.


class Heartbeat:
    """One VT cursor position query per interval. No synthesized input."""
    frames = ("⡀⢀⡀", "⡄⡀⢀", "⡆⡄⡀", "⡇⡆⡄", "⡆⡇⡆", "⡄⡆⡇")

    def __init__(self, interval):
        self.interval = interval
        self.sent = None
        self.pending = False
        self.confirmed = None
        self.last_reply = None
        self.next = monotonic() + interval

    def tick(self, output, timestamp):
        if not self.interval or timestamp < self.next:
            return
        self.next = timestamp + self.interval
        if self.pending or not output.responds_to_cpr:
            self.confirmed = False
        self.pending = output.responds_to_cpr
        self.sent = timestamp
        if self.pending:
            output.ask_for_cpr()

    def acknowledge(self, timestamp):
        if self.pending and timestamp < self.next:
            self.pending = False
            self.confirmed = True
            self.last_reply = timestamp

    def label(self, timestamp):
        if not self.interval:
            return ""
        age = timestamp - self.sent if self.sent is not None else 1
        dots = self.frames[min(int(max(0, age) * 10), 5)] if age < .6 else self.frames[0]
        state = "✓" if self.confirmed else "?" if self.confirmed is False else "…"
        return f"SSH {dots} {state}"


class IdleTimeout(Exception):
    def __init__(self, draft=""):
        self.draft = draft


class TerminalPolicy:
    def __init__(self, app, minutes, interval, disconnect):
        self.app = app
        self.timeout = minutes * 60
        self.heartbeat = Heartbeat(interval if ssh_terminal() else 0)
        self.disconnect = disconnect
        self.hangup = False
        self.expired = False
        self.waiting = None
        self.warning = self.label = ""
        self.previous = None
        self.touch()

    def bind(self, app):
        app.key_processor.before_key_press += self.touch
        if ssh_terminal():
            # SSH can split a VT sequence across reads. Some clients send
            # an explicit default modifier or a press/repeat event type.
            ssh_keys()
            app.ttimeoutlen = 1.0
        if self.heartbeat.interval:
            app.terminal_size_polling_interval = .1

    def connected(self, timestamp):
        beat = self.heartbeat
        if beat.last_reply is not None and timestamp - beat.last_reply > 3 * beat.interval:
            return False
        link = getattr(getattr(self.app, "ui", None), "attachment", None)
        return link.foreground if link else foreground_terminal()

    def install(self):
        if hasattr(signal, "SIGHUP") and threading.current_thread() is threading.main_thread():
            self.previous = signal.signal(signal.SIGHUP, self._hangup)

    def close(self):
        if self.hangup:
            finish_output()
        if self.previous is not None:
            signal.signal(signal.SIGHUP, self.previous)
            self.previous = None

    def _hangup(self, *_):
        self.hangup = True

    def touch(self, *_):
        self.start = monotonic()

    def waiting_offline(self, terminal, timestamp):
        waiting = terminal._approval or (None if terminal._busy else terminal._request)
        if not self.timeout or not waiting or terminal._pending_inputs or self.connected(timestamp):
            self.start = None
            return False
        if self.start is None or waiting is not self.waiting:
            self.start, self.waiting = timestamp, waiting
        return True

    def countdown(self, terminal, timestamp):
        self.warning = ""
        if not self.waiting_offline(terminal, timestamp):
            return False
        jobs = self.app.processes.list_jobs() if self.app.processes and not terminal._approval else []
        active = [j["purpose"] for j in jobs if not j["complete"]]
        if "task" in active:
            self.start = timestamp
            return False
        left = math.ceil(self.start + self.timeout - timestamp)
        if 0 < left <= 300:
            action = "拒绝审批并退出" if terminal._approval else "自动退出"
            self.warning = f" 终端断连 · {left//60:02}:{left%60:02} 后{action}，按键继续"
            if active:
                self.warning += " · 退出将清理后台进程"
        return left <= 0

    def tick(self, terminal, app, buffer, finish):
        timestamp = monotonic()
        heartbeat = self.heartbeat
        if self.hangup:
            if not app.is_done:
                app.exit()
            return
        previous = self.label, self.warning
        due = not self.expired and self.countdown(terminal, timestamp)
        if not due:
            heartbeat.tick(app.output, timestamp)
        self.label = heartbeat.label(timestamp)
        if due:
            self.expired = True
            if terminal._approval:
                terminal._cancel()
            elif terminal._request:
                draft = terminal.expand_draft(buffer.text) if terminal._request["kind"] == "read" else ""
                finish(error=IdleTimeout(draft))
        if previous != (self.label, self.warning):
            app.invalidate()

    def disconnected(self, ui):
        self.hangup = True
        if self.disconnect == "exit":
            ui.exit_requested = True
        if (self.disconnect == "background" and ui._busy and ui._accept_followups and not ui._approval
                and not ui.has_pending_inputs() and self.app.session.enabled and not self.app.session.viewer):
            ui.detached = True
            log_event(self.app.session, "background_started")
            return True
        return False
