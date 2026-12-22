"""Reconnect a Linux foreground terminal to its existing detached worker."""
import asyncio
import os
import socket
import struct
import sys
from contextlib import closing


class Resumed(Exception):
    """The foreground invocation has finished serving an existing worker."""


def supported():
    return sys.platform.startswith("linux") and hasattr(socket, "send_fds")


def _address(ticket):
    return f"\0miniagent-{os.getuid()}-{ticket}"


def _same_user(channel):
    credentials = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", credentials)[1] == os.getuid()


def listen(ticket):
    if not supported():
        return None
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(_address(ticket))
        server.listen(1)
        server.settimeout(.1)
        return server
    except OSError:
        server.close()
        return None


def _restore(ui, peer, fds):
    from .terminal_runtime import ensure_app

    for target, fd in enumerate(fds):
        os.dup2(fd, target)
    ui._ui_thread = ui._ui_error = None
    ui._ui_ready.clear()
    ui.detached = ui._closed = False
    ui._scroll_line = None
    ui.attachment = peer
    if ui.policy:
        ui.policy.heartbeat.last_reply = None
        ui.policy.touch()
    ensure_app(ui, None)
    ui.notice("已接回后台任务，继续使用原进程和权限。")


def accept(server, ui, action):
    try:
        peer, _ = server.accept()
    except OSError:
        return False
    fds = []
    try:
        peer.settimeout(2)
        if not _same_user(peer):
            return False
        mode, fds, _, _ = socket.recv_fds(peer, 32, 3)
        if len(fds) != 3 or not all(os.isatty(fd) for fd in fds):
            return False
        with ui._lock:
            if not ui.detached or ui._cancel_event is not action or action.is_set():
                return False
            if mode not in (b"default", ui.approval.encode()):
                return False
            peer.sendall(b"1")
            _restore(ui, peer, fds)
            return True
    except (OSError, EOFError):
        return ui.attachment is peer
    finally:
        for fd in fds:
            os.close(fd)
        if ui.attachment is not peer:
            peer.close()


def _connect(ticket, mode):
    with closing(socket.socket(socket.AF_UNIX)) as client:
        client.settimeout(3)
        client.connect(_address(ticket))
        if not _same_user(client):
            return False
        socket.send_fds(client, [mode.encode()], [0, 1, 2 if os.isatty(2) else 1])
        if client.recv(1) != b"1":
            return False
        client.settimeout(None)
        # Keep the shell's foreground process alive until exit or another detach.
        while True:
            try:
                if not client.recv(1):
                    return True
            except KeyboardInterrupt:
                continue
            except OSError:
                return True


async def _suspend(ticket, mode):
    from prompt_toolkit.application import in_terminal
    async with in_terminal():
        return _connect(ticket, mode)


def resume(app):
    """A stale marker, busy foreground session or explicit view stays a viewer."""
    import uuid
    from .background import _marker

    ui, args = app.ui, app.args
    if not (app.session.follow_busy and supported() and ui.release and not args.image and not args.manager):
        return
    mode = ui.approval if ui.approval != "trust" or args.trust else "default"
    try:
        ticket = uuid.UUID(_marker(app.session).read_text(encoding="ascii")).hex
        if ui._ui_thread:
            terminal = ui._app
            connected = terminal.context.copy().run(
                asyncio.run_coroutine_threadsafe, _suspend(ticket, mode), terminal.loop).result()
        else:
            connected = _connect(ticket, mode)
    except (ValueError, OSError):
        return
    if connected:
        ui.release = None
        ui.detached = True
        raise Resumed()
