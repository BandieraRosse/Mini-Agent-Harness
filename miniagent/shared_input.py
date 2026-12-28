"""Forward terminal text to a busy session's sole writer, never to its keyboard."""
from contextlib import closing, contextmanager, suppress
import json
import threading

from .config import write_private
from .storage import checked, workspace_root
from .terminal_channel import Listener, connect, private_address


def _endpoint(session):
    return checked(workspace_root(session.workspace) / 'locks' / f"input-{session.data['id']}.key")


def _accepting(ui, action):
    return (ui._cancel_event is action and not action.is_set() and ui._accept_followups
            and not ui._stopping and not ui.detached and not ui._closed
            and ui._approval is None and ui._request is None and len(ui._pending_inputs) < 64)


def _valid(text):
    return (isinstance(text, str) and 0 < len(text) <= 256000 and text.strip()
            and not text.lstrip().startswith('/') and '\x00' not in text)


def forward(app, prompt):
    if app.pending_images or app.clarify_next or not _valid(prompt):
        raise ValueError('共享输入仅支持普通文本（最多 256000 字符），不支持附件或澄清模式。')
    session, ui = app.session, app.ui
    try:
        peer = connect(private_address(_endpoint(session)))
    except (OSError, EOFError, ValueError):
        raise ValueError('执行窗口暂不接受追加输入，当前为只读查看。') from None
    with closing(peer):
        try:
            peer.send('followup', [session.data['id'], ui.approval, session.redact(prompt)])
            status, _ = peer.receive()
        except (OSError, EOFError, ValueError):
            raise ValueError('未收到排队确认，请先核对会话，避免重复发送。') from None
    if status == 'mode':
        raise ValueError('与执行窗口的权限模式不同，未发送。')
    if status != 'queued':
        raise ValueError('执行窗口暂不接受输入，未发送。')
    ui.notice('已在执行窗口排队，尚未写入对话。')


def _enqueue(app, action, stopped, frame):
    kind, payload = frame
    if kind != 'followup' or not isinstance(payload, list) or len(payload) != 3:
        return 'invalid'
    identifier, mode, text = payload
    if not _valid(text):
        return 'invalid'
    ui = app.ui
    with ui._lock:
        if mode != ui.approval:
            return 'mode'
        if (stopped.is_set() or not _accepting(ui, action)
                or app.session.data['id'] != identifier or app.session._writer is None):
            return 'busy'
        ui._pending_queue.enqueue(app.session.redact(text.strip()))
        return 'queued'


def _serve(server, app, action, stopped):
    while not stopped.is_set():
        try:
            with closing(server.accept()) as peer:
                peer.send(_enqueue(app, action, stopped, peer.receive()))
        except (OSError, EOFError, ValueError, RecursionError):
            continue


@contextmanager
def receiving(app):
    """An unavailable listener must not prevent the local user from working."""
    action = app.ui._cancel_event
    if not app.session.enabled or action is None or not app.ui.editor or app.session.viewer:
        yield
        return
    server = path = None
    stopped = threading.Event()
    try:
        try:
            server = Listener()
            path = _endpoint(app.session)
            write_private(path, json.dumps(server.address()))
            threading.Thread(target=_serve, args=(server, app, action, stopped),
                             name='session-input', daemon=True).start()
        except (OSError, ValueError, RuntimeError):
            app.ui.notice('共享输入不可用，本窗口仍可正常输入。')
        yield
    finally:
        with app.ui._lock:
            stopped.set()
        if server:
            server.close()
        if path:
            with suppress(OSError):
                path.unlink(missing_ok=True)
