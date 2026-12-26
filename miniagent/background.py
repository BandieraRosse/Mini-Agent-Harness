"""Keep the original agent process alive when its terminal is dismissed."""

import json
import os
from contextlib import closing, suppress
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from .terminal_channel import Listener, connect


def _marker(session):
    from .storage import checked, workspace_root
    return checked(workspace_root(session.workspace) / "locks" / f"background-{session.data['id']}")


def configure_streams():
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")


def release_task(app):
    from .lifecycle import log_event
    session, ui = app.session, app.ui
    if ui.sudo:
        ui.sudo.revoke()
    if not (ui.policy and ui.policy.hangup):
        log_event(session, "background_started")
    try:
        watch_handoff(session, ui)
    except (ValueError, OSError, RuntimeError):
        ui.notice("后台接管不可用，任务结束后可恢复。")
    ui.attachment.detach(session.data["id"])
    ui.attachment = None


def request_handoff(session):
    """Only a detached worker with this exact ticket can receive the request."""
    from .storage import checked
    marker = _marker(session)
    try:
        ticket = uuid.UUID(marker.read_text(encoding="ascii"))
        checked(marker.with_suffix("." + ticket.hex)).touch(mode=0o600)
        return True
    except (OSError, ValueError):
        return False


def watch_handoff(session, ui):
    from . import reattach
    from .config import write_private
    from .storage import checked
    marker = _marker(session)
    ticket = uuid.uuid4().hex
    request = checked(marker.with_suffix("." + ticket))
    action = ui._cancel_event
    if action is None or not ui.detached:
        return
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    endpoint = reattach.endpoint(marker, ticket)
    server = None
    try:
        if ui.attachment:
            server = Listener()
            write_private(endpoint, json.dumps(server.address()))
        write_private(marker, ticket)
    except BaseException:
        if server:
            server.close()
        endpoint.unlink(missing_ok=True)
        raise

    def watch():
        try:
            while ui._cancel_event is action and not action.is_set():
                if server:
                    if reattach.accept(server, ui, action):
                        break
                else:
                    action.wait(.1)
                if request.exists():
                    with ui._lock:
                        if ui._cancel_event is action and ui._cancel:
                            ui._cancel()
                    break
        finally:
            if server:
                server.close()
                endpoint.unlink(missing_ok=True)
            with ui._lock:
                if marker.exists() and marker.read_text(encoding="ascii") == ticket:
                    marker.unlink(missing_ok=True)
            request.unlink(missing_ok=True)

    # Finish cleanup before the detached worker exits normally.
    threading.Thread(target=watch, name="background-handoff", daemon=False).start()


def _win_vt100_enabled():
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    handle = wintypes.HANDLE(kernel32.GetStdHandle(-11))
    original = wintypes.DWORD(0)
    if not kernel32.GetConsoleMode(handle, ctypes.byref(original)):
        return False
    try:
        return kernel32.SetConsoleMode(handle, wintypes.DWORD(0x0001 | 0x0004)) == 1
    finally:
        kernel32.SetConsoleMode(handle, original)


def can_launch_tty():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return False
    return _win_vt100_enabled() if os.name == "nt" else True


def can_launch(args):
    if (args.plain or args.no_save or args.task or args.prompt or getattr(args, "goal", False)
            or args.list_workspaces or args.list_sessions
            or args.list_skills):
        return False
    return can_launch_tty()


WORKER = ("import sys; sys.path[:int(sys.path[:1] == [''])] = [sys.argv.pop(1)]; "
          "from miniagent.background import worker; raise SystemExit(worker())")


def start_worker(arguments, server):
    root = str(Path(__file__).resolve().parent.parent)
    options = dict(creationflags=subprocess.CREATE_NO_WINDOW) if os.name == "nt" else dict(start_new_session=True)
    process = subprocess.Popen([sys.executable, "-c", WORKER, root, *arguments],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
    try:
        # The bootstrap capability travels only through a private inherited pipe.
        with process.stdin:
            process.stdin.write(json.dumps(server.address()).encode("ascii"))
        return process
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise


def accept_worker(process, server):
    try:
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            try:
                return server.accept()
            except (EOFError, OSError, ValueError):
                continue
        raise OSError("工作进程未连接")
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise


def spawn(arguments, server):
    process = start_worker(arguments, server)
    return process, accept_worker(process, server)


def launch(arguments, workspace):
    try:
        with closing(Listener()) as server:
            process = start_worker(arguments, server)
            try:
                from .terminal_client import Console
                console = Console(workspace)
                channel = accept_worker(process, server)
            except BaseException:
                if process.poll() is None:
                    process.kill()
                process.wait()
                raise
        result = console.serve(channel)
        with suppress(subprocess.TimeoutExpired):
            process.wait(.1)
        return result
    except OSError as error:
        print(f"无法启动终端：{error}", file=sys.stderr)
        return 1


def worker():
    from .cli import main
    from .terminal_link import TerminalLink
    with closing(connect(json.loads(sys.stdin.buffer.read(256)))) as channel:
        kind, display = channel.receive()
        if kind != "display":
            return 1
        link = TerminalLink(channel, display)
        link.start()
        return main(sys.argv[1:], link=link)
