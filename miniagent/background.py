"""Keep the original agent process alive when its terminal is dismissed."""

import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

from .storage import checked, workspace_root
from . import reattach


def _marker(session):
    return checked(workspace_root(session.workspace) / "locks" / f"background-{session.data['id']}")


def release_task(app, release):
    from .lifecycle import log_event
    session, ui = app.session, app.ui
    log_event(session, "background_started")
    try:
        watch_handoff(session, ui)
    except (ValueError, OSError, RuntimeError):
        ui.notice("后台接管不可用，任务结束后可恢复。")
    if ui.attachment:
        detach(None, session.data["id"])
        ui.attachment.close()
        ui.attachment = None
    else:
        release(session.data["id"])


def request_handoff(session):
    """Only a detached worker with this exact ticket can receive the request."""
    marker = _marker(session)
    try:
        ticket = uuid.UUID(marker.read_text(encoding="ascii"))
        checked(marker.with_suffix("." + ticket.hex)).touch(mode=0o600)
        return True
    except (OSError, ValueError):
        return False


def watch_handoff(session, ui):
    marker = _marker(session)
    ticket = uuid.uuid4().hex
    request = checked(marker.with_suffix("." + ticket))
    action = ui._cancel_event
    if action is None or not ui.detached:
        return
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    server = reattach.listen(ticket)
    marker.write_text(ticket, encoding="ascii")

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
            if marker.exists() and marker.read_text(encoding="ascii") == ticket:
                marker.unlink(missing_ok=True)
            request.unlink(missing_ok=True)

    # Finish cleanup before the detached worker exits normally.
    threading.Thread(target=watch, name="background-handoff", daemon=False).start()


def _inherit(writer):
    if os.name != 'nt':
        return writer, dict(pass_fds=(writer,))
    import msvcrt
    handle = msvcrt.get_osfhandle(writer)
    os.set_handle_inheritable(handle, True)
    startup = subprocess.STARTUPINFO()
    startup.lpAttributeList = {'handle_list': [handle]}
    return handle, dict(startupinfo=startup)


def can_launch(args):
    return not (args.plain or args.no_save or args.task or args.prompt or args.list_workspaces
                or args.list_sessions or args.list_skills) and sys.stdin.isatty() and sys.stdout.isatty()


def launch(arguments):
    """The shell waits for this launcher until the worker exits or releases it."""
    reader, writer = os.pipe()
    with os.fdopen(reader, 'rb') as channel:
        try:
            token, options = _inherit(writer)
            root = str(Path(__file__).resolve().parent.parent)
            # Replace the implicit -c working directory with the launcher's package root.
            code = ("import sys; sys.path[:int(sys.path[:1] == [''])] = [sys.argv.pop(1)]; "
                    "from miniagent.background import worker; "
                    f"raise SystemExit(worker({token}))")
            process = subprocess.Popen([sys.executable, '-c', code, root, *arguments], **options)
        finally:
            os.close(writer)
        while True:
            try:
                if channel.read(1):
                    return 0
                return process.wait()
            except KeyboardInterrupt:
                # The worker receives the same foreground signal and restores the tty.
                continue


def worker(token):
    from .cli import main
    if os.name == 'nt':
        import msvcrt
        token = msvcrt.open_osfhandle(token, os.O_WRONLY | os.O_BINARY)
    os.set_inheritable(token, False)
    with os.fdopen(token, 'wb', buffering=0) as channel:
        return main(sys.argv[1:], release=lambda identifier: detach(channel, identifier))


def detach(channel, identifier):
    """Called after prompt-toolkit has restored the tty. Never restart the task."""
    if os.name != 'nt' and os.getsid(0) != os.getpid():
        os.setsid()
    print(f'任务已转入后台（PID {os.getpid()}）。用 miniagent --resume {identifier} 恢复。'
          '需要新审批的操作将被拒绝。', flush=True)
    with open(os.devnull, 'r+b') as null:
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
    if os.name == 'nt':
        import ctypes
        ctypes.windll.kernel32.FreeConsole()
    if channel:
        channel.write(b'1')
