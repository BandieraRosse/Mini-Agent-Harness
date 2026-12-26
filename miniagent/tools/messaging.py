"""Peer discovery and asynchronous delivery in the current workspace."""
from ..collaboration import Collaboration, peers
from ..mailbox import Inbox, send


class SessionChannel(Inbox):
    def __init__(self, session, ui, tools):
        super().__init__(session, ui)
        self.tools = tools
        self.activity = None
        self._notified_session = None
        self._notified = {}

    def _session_notified(self):
        identifier = self.session.data["id"]
        if self._notified_session != identifier:
            self._notified_session = identifier
            self._notified = {}
        return self._notified

    @property
    def status(self):
        activity = self.activity
        count = activity.active_count if activity else 0
        parts = [f"✉ {self.unread}" if self.unread else "", f"协作 {count}" if count else ""]
        return " · ".join(filter(None, parts))

    def start(self):
        self.received = 0
        if isinstance(self.tools, MessagingTools) and self.tools.messaging_allowed("list_sessions"):
            self.activity = self.tools.collaboration = Collaboration(self.session, self.ui, notified=self._session_notified())
            self.activity.publish()

    def finish(self):
        if self.activity:
            self.activity.publish(running=False)
            self.activity = self.tools.collaboration = None

    def inject(self, messages, fits):
        if self.activity and self.tools.permitted("list_sessions"):
            self.activity.inject(messages, fits)


class MessagingTools:
    collaboration = None

    def messaging_allowed(self, name):
        session = self.session
        return bool(session and session.enabled and session.workspace == self.workspace and
                    (name == "list_sessions" or not session.viewer and self.permission_mode() != "read-only"))

    def _list_sessions(self):
        rows = [{"id": p["id"], "title": p["title"], "status": "running",
                 "recent_edits": list(p["edits"])[-5:]} for p in peers(self.session) if p["running"]]
        return {"ok": True, "sessions": rows[:32], "truncated": len(rows) > 32}

    def _send_message(self, target, message):
        if self.collaboration and self.collaboration.sent >= 16:
            raise ValueError("本轮已发送 16 条协作消息，请停止自动往返。")
        result = send(self.session, target, self.redact(message), self._check_cancelled)
        if self.collaboration:
            self.collaboration.sent += 1
            self.collaboration.ui.notice(f"✉ 已投递至 {result['target']}\n{self.redact(message)}")
        return result
