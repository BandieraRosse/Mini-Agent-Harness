"""Switch the foreground console directly to the original worker."""
import asyncio
import json
import os
import uuid

from .storage import checked


class Resumed(Exception):
    """The foreground invocation has finished serving an existing worker."""


def endpoint(marker, ticket):
    return checked(marker.with_suffix(f".{ticket}.terminal"))


def _restore(ui, link):
    from .terminal_runtime import ensure_app

    link.start()
    ui._ui_thread = ui._ui_error = None
    ui._ui_ready.clear()
    ui.detached = ui._closed = False
    ui._scroll_line = None
    ui.attachment = link
    ui.editor.app.input, ui.editor.app.output = link.input, link.output
    if ui.policy:
        ui.policy.hangup = False
        ui.policy.heartbeat.last_reply = None
        ui.policy.touch()
    ensure_app(ui, None)
    ui.notice("已接回后台任务，继续使用原进程和权限。")


def accept(server, ui, action):
    from .terminal_link import TerminalLink
    peer = link = None
    try:
        peer = server.accept()
        kind, request = peer.receive()
        if kind != "resume":
            return False
        mode, display = request
        link = TerminalLink(peer, display)
        with ui._lock:
            if not ui.detached or ui._cancel_event is not action or action.is_set():
                return False
            if mode not in ("default", ui.approval):
                return False
            peer.send("ready")
            _restore(ui, link)
            return True
    except (OSError, EOFError, TypeError, ValueError, RecursionError):
        return link is not None and ui.attachment is link
    finally:
        if peer and (not link or ui.attachment is not link):
            peer.close()


def _address(session):
    from .background import _marker
    marker = _marker(session)
    ticket = uuid.UUID(marker.read_text(encoding="ascii")).hex
    path = endpoint(marker, ticket)
    info = path.stat()
    if info.st_size > 256 or info.st_nlink != 1:
        raise ValueError("无效终端记录")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("终端记录权限不安全")
    return json.loads(path.read_text(encoding="ascii"))


async def _suspend(link, request):
    from prompt_toolkit.application import in_terminal
    async with in_terminal():
        return link.request("switch", request)


def resume(app):
    """A stale marker, busy foreground session or explicit view stays a viewer."""
    ui, args = app.ui, app.args
    if not (app.session.follow_busy and ui.attachment and ui.release and not args.view and not args.image and not args.manager):
        return
    mode = ui.approval if ui.approval != "trust" or args.trust else "default"
    try:
        request = [_address(app.session), mode]
        if ui._ui_thread:
            terminal = ui._app
            connected = terminal.context.copy().run(
                asyncio.run_coroutine_threadsafe, _suspend(ui.attachment, request), terminal.loop).result()
        else:
            connected = ui.attachment.request("switch", request)
    except (ValueError, OSError):
        return
    if connected:
        ui.release = None
        ui.detached = True
        raise Resumed()
