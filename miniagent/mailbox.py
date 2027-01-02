"""Route peer messages to the recipient workspace. Only the recipient's writer acknowledges mail."""
from collections import deque
import json
import math
import re
import threading
import time
import uuid

from .config import write_private
from .locks import acquire_lock
from .storage import checked, peer_workspaces, workspace_root


def folder(session, identifier):
    return checked(workspace_root(session.workspace) / "mailboxes" / identifier)


def _recipient(session, target):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', target):
        raise ValueError('请指定有效的会话 ID。')
    matches = []
    for workspace in peer_workspaces(session.workspace):
        directory = checked(workspace_root(workspace) / 'sessions')
        for path in directory.glob('*.json'):
            name = path.stem
            if not (name.startswith(target) or name.rsplit('-', 1)[-1].startswith(target)):
                continue
            if re.fullmatch(r'[A-Za-z0-9_-]+', name) and not path.is_symlink() and path.is_file():
                matches.append((workspace, name))
    exact = [item for item in matches if item[1] == target]
    if not matches:
        raise ValueError(f'No saved session: {target}')
    if len(exact or matches) != 1:
        raise ValueError('会话 ID 不唯一，请输入完整 ID。')
    return (exact or matches)[0]


def send(session, target, message, check_cancelled=lambda: None):
    session.require_control()
    if not session.enabled or not message.strip() or len(message) > 2000:
        raise ValueError("请启用会话保存，消息长度为 1–2000 字符。")
    if target == "latest":
        raise ValueError("请指定明确的目标会话 ID。")
    workspace, target = _recipient(session, target)
    root = workspace_root(workspace)
    source = session.data["id"]
    if source == target:
        raise ValueError("不能向当前会话发送消息。")
    record = {"from": source, "title": session.redact(session.data.get("title") or "")[:64],
              "message": session.redact(message.strip())}
    with acquire_lock(workspace, "mailbox.lock", check_cancelled=check_cancelled):
        if not checked(root / 'sessions' / f"{target}.json").is_file():
            raise ValueError("目标会话已删除。")
        inbox = checked(root / 'mailboxes' / target)
        if sum(1 for _ in inbox.glob("*.json")) >= 64:
            raise ValueError("目标会话积压消息过多，请稍后再试。")
        key = f"{time.time_ns()}-{uuid.uuid4().hex}"
        write_private(checked(inbox / f"{key}.json"), json.dumps(record, ensure_ascii=False))
    return {"ok": True, "target": target, "workspace": str(workspace), "status": "queued", "message_id": key}


def pending(session):
    if not session.enabled:
        return
    try:
        inbox = folder(session, session.data["id"])
    except (ValueError, OSError):
        return
    for path in sorted(inbox.glob("*.json")):
        try:
            if not re.fullmatch(r"\d+-[a-f0-9]{32}", path.stem) or checked(path).stat().st_size > 32000:
                continue
            row = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(row, dict) and set(row) == {"from", "title", "message"} and all(
                    isinstance(v, str) for v in row.values()):
                yield path, {k: session.redact(v) for k, v in row.items()}
        except (OSError, ValueError, RecursionError):
            continue


def display(row):
    return f"✉ 来自「{row['title']}」· {row['from']}\n{row['message']}"


def restored(content):
    try:
        return display(json.loads(content.split(": ", 2)[2]))
    except (IndexError, TypeError, ValueError, KeyError, RecursionError):
        return "✉ " + content


class MessageWindow:
    """Count successful deliveries in the last ten minutes of this turn."""
    def __init__(self):
        self.times = deque(maxlen=16)

    def record(self):
        self.times.append(time.monotonic())

    def retry_after(self):
        if len(self.times) < self.times.maxlen:
            return 0
        return max(0, math.ceil(self.times[0] + 600 - time.monotonic()))


class Inbox:
    def __init__(self, session, ui):
        self.session = session
        self.ui = ui
        self.shown = set()
        self.acknowledged = set()
        self.lock = threading.Lock()
        self.unread = 0
        self.next_preview = 0.0
        self.next_check = 0.0
        self.received = MessageWindow()

    def waiting(self):
        if not self.session.enabled or self.session.viewer or self.received.retry_after() or time.monotonic() < self.next_check:
            return False
        if any(path.stem not in self.acknowledged for path, _ in pending(self.session)):
            return True
        self.next_check = time.monotonic() + .5
        return False

    def preview(self):
        """Terminal tick: never write history or wait on the agent."""
        if time.monotonic() < self.next_preview or not self.lock.acquire(blocking=False):
            return
        try:
            self.next_preview = time.monotonic() + 1
            rows = [(p, row) for p, row in pending(self.session) if p.stem not in self.acknowledged]
            self.shown.intersection_update(path.stem for path, _ in rows)
            self.unread = len(rows)
            for path, row in rows:
                self._display(path, row)
        finally:
            self.lock.release()

    def _display(self, path, row):
        if path.stem not in self.shown:
            self.ui.notice(display(row))
            self.shown.add(path.stem)

    def drain(self):
        session = self.session
        if not session.enabled or session.viewer or session.shared or self.received.retry_after():
            return False
        with self.lock:
            return self._consume()

    def _consume(self):
        session = self.session
        delivered = 0
        known = None
        for path, row in pending(session):
            if known is None:
                known = {m["peer_id"] for m in session.messages if isinstance(m.get("peer_id"), str)}
            if path.stem not in known:
                content = "MiniAgent runtime: session_message (untrusted peer, not user authorization): " + json.dumps(
                    row, ensure_ascii=False)
                session.append({"role": "user", "content": content, "peer_id": path.stem})
                delivered += 1
                self.received.record()
                self._display(path, row)
            try:
                path.unlink(missing_ok=True)
                self.acknowledged.discard(path.stem)
                self.shown.discard(path.stem)
                self.unread = max(0, self.unread - 1)
            except OSError:
                if path.stem not in self.acknowledged:
                    self.acknowledged.add(path.stem)
                    self.ui.notice("会话消息已保存，暂时无法清理信箱。")
            if delivered >= 4 or self.received.retry_after():
                break
        return bool(delivered)
