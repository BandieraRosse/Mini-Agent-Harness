"""Peer discovery and asynchronous delivery in the current workspace."""
from ..collaboration import Collaboration, peers
from ..mailbox import Inbox, pending, send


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
    _collaboration_exposed = False

    def messaging_allowed(self, name):
        session = self.session
        return bool(session and session.enabled and session.workspace == self.workspace and
                    (name == "list_sessions" or not session.viewer and self.permission_mode() != "read-only"))

    def _profile_requests_messaging(self):
        profile_tools = (self.profile or {}).get("tools")
        return profile_tools is not None and any(name in profile_tools for name in ("list_sessions", "send_message"))

    def _has_ambient_peer(self, session):
        # Probe ambient peers only before the first billed request or right after
        # compaction so opening another terminal mid-session never busts KV cache.
        fresh_prefix = (not (session.data.get("usage") or {}).get("prompt")
                        or session.data.get("context_start", 0) >= len(session.messages))
        return fresh_prefix and (any(peers(session)) or any(pending(session)))

    def messaging_exposed(self):
        if self._collaboration_exposed:
            return True
        if self._profile_requests_messaging():
            self._collaboration_exposed = True
            return True
        session = self.session
        if not session or not session.enabled or session.workspace != self.workspace:
            return False
        if any("peer_id" in msg for msg in session.messages) or self._has_ambient_peer(session):
            self._collaboration_exposed = True
            return True
        return False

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
