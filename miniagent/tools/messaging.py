"""Peer discovery and asynchronous delivery across registered workspaces."""
from ..storage import peer_workspaces
from ..collaboration import Collaboration, peers
from ..job_history import handoff
from ..mailbox import Inbox, MessageWindow, send


class SessionChannel(Inbox):
    def __init__(self, session, ui, tools):
        super().__init__(session, ui)
        self.tools = tools
        self.activity = None
        self._notified_session = None
        self._notified = {}
        self._job_boundary = None

    def _session_notified(self):
        identifier = self.session.data["id"]
        if self._notified_session != identifier:
            self._notified_session = identifier
            self._notified = {}
        return self._notified

    @property
    def status(self):
        return f"✉ {self.unread}" if self.unread else ""

    def start(self):
        self.received = MessageWindow()
        if isinstance(self.tools, MessagingTools) and self.tools.messaging_allowed("list_sessions"):
            self.activity = self.tools.collaboration = Collaboration(self.session, self.ui, notified=self._session_notified())
            self.activity.publish()

    def finish(self):
        if self.activity:
            self.activity.publish(running=False)
            self.activity = self.tools.collaboration = None

    def inject(self, messages, fits):
        data = self.session.data
        boundary = data.get('context_start', 0)
        key = (data.get('id'), boundary, (data.get('active_turn') or {}).get('start'))
        if boundary and key != self._job_boundary and isinstance(self.tools, MessagingTools):
            notice = handoff(self.session, self.tools.process_manager, boundary) if self.tools.permitted('poll_command') else None
            if notice is None or fits([*messages, notice]):
                self._job_boundary = key
                if notice:
                    messages.append(notice)
        if self.activity and self.tools.permitted("list_sessions"):
            self.activity.inject(messages, fits)
            if self.tools.permitted('read_file'):
                self.activity.check_files(self.tools._path, messages, fits)


class MessagingTools:
    collaboration = None

    def messaging_allowed(self, name):
        session = self.session
        return bool(session and session.enabled and session.workspace == self.workspace and
                    (name == "list_sessions" or not session.viewer and self.permission_mode() != "read-only"))

    def _list_sessions(self):
        rows = []
        for workspace in peer_workspaces(self.workspace):
            for peer in peers(self.session, workspace):
                if not peer['running']:
                    continue
                if len(rows) == 32:
                    return {'ok': True, 'sessions': rows, 'truncated': True}
                rows.append(dict(id=peer['id'], title=peer['title'], workspace=str(workspace),
                                 status='running', recent_edits=list(peer['edits'])[-5:]))
        return {'ok': True, 'sessions': rows, 'truncated': False}

    def _send_message(self, target, message):
        if self.collaboration and (delay := self.collaboration.sent.retry_after()):
            raise ValueError(f"最近 10 分钟已发送 16 条协作消息，本条未投递。{delay} 秒后可再发，请合并更新，勿自动重试。")
        result = send(self.session, target, self.redact(message), self._check_cancelled)
        if self.collaboration:
            self.collaboration.sent.record()
            self.collaboration.ui.notice(f"✉ 已投递至 {result['target']}\n{self.redact(message)}")
        return result
