"""Session selection, single-writer handoff and read-only monitoring."""
from contextlib import contextmanager
from functools import cached_property
import shutil
from time import monotonic, sleep

from .background import request_handoff
from .locks import LockBusyError, acquire_lock, acquire_path_lock
from .mailbox import folder
from .collaboration import activity_path
from .lifecycle import log_event
from .input import MenuBack
from .session_title import TitleRequest
from .session_catalog import storage_label
from .session_checkpoint import history_dir
from .session_journal import journal_path, read_checkpoint, signature
from .sessions import Session
from .storage import checked, workspaces


class SessionManager:
    def __init__(self, app):
        self.app = app
        self.title_request = None
        self.last = None
        self.next_poll = 0
        self.unchanged = 0
        self.error = None

    @property
    def session(self):
        return self.app.session

    def update_title(self, first_prompt):
        if first_prompt is None:
            self.apply_title()
            return
        self.app.update_header()
        if self.app.args.no_auto_title or not first_prompt.strip():
            return
        try:
            request = TitleRequest(self.app, first_prompt)
            request.thread.start()
            self.title_request = request
        except (RuntimeError, ValueError, OSError):
            pass

    def close_for_switch(self):
        """Release the current session only after its pending changes are saved."""
        self.cancel_title()
        self.session.flush()
        self.session.close()

    def cancel_title(self):
        if self.title_request:
            self.title_request.client.cancel()
            self.title_request = None

    def idle(self):
        session = self.session
        if session._writer is None or self.app.ui.detached:
            return
        if any(not job["complete"] for job in self.app.processes.list_jobs()):
            return
        self.last = session.share()

    def prepare_write(self):
        session = self.session
        if session.shared or session.follow_busy:
            self._claim()
        session.require_control()

    def forward_if_busy(self, prompt):
        from .shared_input import forward
        session = self.session
        if session.shared or (session.follow_busy and self._available()):
            self._claim()
        if not session.follow_busy:
            session.require_control()
            return False
        try:
            forward(self.app, prompt)
        except ValueError:
            self.app.ui.draft = prompt
            raise
        return True

    def _claim(self):
        session = self.session
        previous = session.data
        was_viewer = session.viewer
        if session.shared and session.reclaim(self.last):
            return
        session.load(previous["id"], follow_busy=True)
        if session.viewer:
            self.last = None
        if session.data != previous or was_viewer != session.viewer:
            self.display_snapshot(session, session.data)
        if not session.viewer:
            self.app.sync_config()

    def apply_title(self):
        request = self.title_request
        if request and not request.thread.is_alive():
            self.title_request = None
            try:
                self.prepare_write()
                if request.apply(self.session):
                    self.app.update_header()
            except (OSError, ValueError):
                self.app.ui.notice("会话标题暂未保存。")

    def sync(self):
        session = self.session
        if self.title_request and not self.title_request.thread.is_alive():
            self.apply_title()
            self.next_poll = 0
        if monotonic() < self.next_poll:
            return False
        self.next_poll = monotonic() + 2
        try:
            self.idle()
            if ((session.shared and signature(session.path) != self.last)
                    or (session.follow_busy and self._available())):
                self._claim()
                self.idle()
                return True
            return session.viewer and self._refresh(session)
        except (ValueError, OSError) as error:
            if str(error) != self.error:
                self.app.ui.error(f"同步暂停，将重试：{error}")
                self.error = str(error)
            return False

    def _available(self):
        try:
            with acquire_lock(self.app.workspace, f"session-{self.session.data['id']}.lock"):
                return True
        except LockBusyError:
            return False

    def _refresh(self, session):
        before = signature(session.path)
        if before == self.last:
            self.unchanged += 1
        else:
            # The writer may rotate the journal between two reads. Retry next tick.
            incremental = self.last is not None and before[0] is not None and before[0] == self.last[0]
            data = session._read_session(session.data["id"], live=True, incremental=incremental)
            if signature(session.path) != before:
                return False
            self.last, self.error, self.unchanged = before, None, 0
            if session.data != data:
                self.display_snapshot(session, data)
                self.next_poll = monotonic() + .5
                return True
        running = session.data.get("status") in ("running", "waiting_jobs")
        self.next_poll = monotonic() + (.5 if running else 5 if self.unchanged > 5 else 2)
        return False

    def display_snapshot(self, session, data):
        with self.app.ui._lock:
            session.data = data
            self.app.ui.restore(session.messages, data)
            self.app.update_header()

    def handoff(self, view):
        if view == self.session.viewer or not self.session.enabled or not self.session.messages:
            raise ValueError("需要已保存的会话，且当前角色必须与目标不同。")
        if any(not job["complete"] for job in self.app.processes.list_jobs()):
            raise ValueError("仍有进程运行，请先完成或停止任务。")
        if not view and not self._available() and request_handoff(self.session):
            deadline = monotonic() + 5
            while not self._available() and monotonic() < deadline:
                sleep(.1)
            if not self._available():
                raise ValueError("已请求后台任务停止，仍在等待释放写锁。请稍后重试 /takeover。")
        self.app.load(self.session.data["id"], view=view, takeover=not view)
        if view:
            log_event(self.session, "control_released")

    @contextmanager
    def edit(self, identifier):
        self.session.require_control()
        if not self.session.enabled:
            raise ValueError("--no-save 下不能管理已保存的会话。")
        identifier = self.session._resolve_id(identifier)
        if identifier == self.session.data["id"]:
            self.prepare_write()
            yield self.session
            return
        other = Session(self.app.workspace, "", "", redact=self.app.redact)
        try:
            other.load(identifier)
            yield other
        finally:
            other.close()

    def change(self, identifier, **fields):
        with self.edit(identifier) as session:
            if not session.messages:
                raise ValueError("尚无对话。")
            if "title" in fields:
                fields["title_source"] = "manual"
                fields["title"] = self.app.redact(" ".join(fields["title"].split()))[:90]
                if not fields["title"]:
                    raise ValueError("请输入会话标题。")
            session.data.update(fields)
            session.save()
        if "title" in fields and session is self.session:
            self.cancel_title()
            self.app.update_header()
        self.app.ui.notice("会话信息已更新。")

    def delete(self, identifier, *, empty_only=False):
        self.session.require_control()
        identifier = self.session._resolve_id(identifier)
        if identifier == self.session.data["id"] or not self.session.enabled:
            raise ValueError("请先切换会话并启用保存。")
        path = self.session.directory / (identifier + ".json")
        with self.session._acquire_writer(identifier):
            data = read_checkpoint(path)
            if data.get("id") != identifier or (empty_only and data["messages"]):
                raise ValueError("会话已变更，已取消删除。")
            history = history_dir(path)
            media = checked(path.with_suffix(".media"))
            journal = journal_path(path)
            with acquire_lock(self.session.workspace, "mailbox.lock", check_cancelled=lambda: None):
                inbox = folder(self.session, identifier)
                activity_path(self.session, identifier).unlink(missing_ok=True)
                if inbox.is_dir():
                    shutil.rmtree(inbox)
                path.unlink()
            journal.unlink(missing_ok=True)
            if history.is_dir():
                shutil.rmtree(history)
            if media.is_dir():
                shutil.rmtree(media)

    @cached_property
    def _lock_directory(self):
        return self.session.directory.parent / 'locks'

    def state(self, row):
        if row["id"] == self.session.data["id"] and not self.session.viewer and self.session.enabled:
            return "当前"
        try:
            path = self._lock_directory / f"session-{row['id']}.lock"
            with acquire_path_lock(path, existing=True):
                pass
        except LockBusyError:
            return "运行中" if row["status"] in ("running", "waiting_jobs") else "已连接"
        except FileNotFoundError:
            pass  # A display-only probe must not create locks or update manifests.
        return "中断" if row["status"] in ("interrupted", "running", "waiting_jobs") else "已保存"

    def menu(self, query=""):
        rows = self.session.list_saved(all_sessions=True)
        selected = self.select(rows, query)
        if selected:
            self.actions(next(r for r in rows if r["id"] == selected))

    def select(self, rows, query):
        ui = self.app.ui
        empty = [r for r in rows if not r["count"]]
        total = self.storage_size()
        options = [("search", "搜索标题或 ID"), ("folders", "其他工作区"), ("archive", "查看归档"),
                   ("empty", f"清理空记录 ({len(empty)})")]
        visible = [r for r in rows if r["count"] and (query or not r["archived"])]
        selected = ui.choose(f"会话管理 · {total / 1048576:.2f} MiB", options + self.choices(visible, query))
        if selected == "search":
            query = ui.ask("标题或 ID").strip()
            selected = ui.choose("搜索结果", self.choices(rows, query))
        elif selected == "archive":
            options = self.choices([r for r in rows if r["archived"]])
            selected = ui.choose("归档", options) if options else None
        elif selected == "folders":
            return self.folders()
        elif selected == "empty":
            return self.cleanup(empty)
        return selected

    def storage_size(self):
        return sum(p.stat().st_size for p in self.session.directory.rglob("*") if not p.is_symlink() and p.is_file())

    def choices(self, rows, query=""):
        return [(r["id"], f"{self.state(r)} {'归档 ' if r['archived'] else ''}{r['id'][-8:]}  "
                 f"{r['updated_at'][:16]}  {r['title'] or '空会话'}")
                for r in rows if query.casefold() in (r["id"] + " " + r["title"]).casefold()]

    def folders(self):
        ui = self.app.ui
        folders = [(r["path"], f"{r['path']} ({r['count']})") for r in workspaces() if r["exists"]]
        path = ui.choose("工作区", folders) if folders else None
        if path:
            other = Session(path, "", "", save=False, redact=self.app.redact)
            for row in other.list_saved():
                ui.print(f"{row['title']}  miniagent -C \"{path}\" --resume {row['id']}")

    def cleanup(self, rows):
        ui = self.app.ui
        if not rows or ui.choose(f"删除 {len(rows)} 个空记录及附件？", [("no", "取消"), ("yes", "删除")]) != "yes":
            return
        count = 0
        for row in rows:
            try:
                self.delete(row["id"], empty_only=True)
                count += 1
            except (OSError, ValueError):
                continue
        ui.notice(f"已删除 {count} 个空会话。")

    def send(self, identifier, message):
        result = self.app.agent.tools.execute("send_message", {"target": identifier, "message": message})
        if not result["ok"]:
            raise ValueError(result["error"])
        self.app.ui.notice(f"✉ 已投递至 {result['target']}（不表示已读）")

    def actions(self, row, *, back=False):
        storage = storage_label(self.session.directory / (row['id'] + '.json'))
        options = [("resume", "恢复"), ("view", "只读查看"), ("name", "重命名"),
                   ("archive", "取消归档" if row["archived"] else "归档"), ("delete", "删除")]
        if row["id"] == self.session.data["id"] and not self.session.viewer:
            options[1] = ("detach", "释放控制权并只读查看")
        elif getattr(self.app, "agent", None) and self.app.agent.tools._allowed("send_message"):
            options.append(("send", "发送消息"))
        options.append(('storage', storage))
        while True:
            action = self.app.ui.choose(
                f"{row['model']} · {row['count']} 条 · {row['tokens']} tokens · {row['id']} · {row['title']}",
                options, back=back)
            if action == 'storage':
                return self.app.ui.notice(storage)
            try:
                return self._act(row, action)
            except MenuBack:
                continue

    def _act(self, row, action):
        ui, identifier = self.app.ui, row["id"]
        if action in ("resume", "view"):
            self.app.load(identifier, view=action == "view")
        elif action == "detach":
            self.handoff(True)
        elif action == "send":
            self.send(identifier, ui.ask("发送消息", back=True))
        elif action == "name":
            self.change(identifier, title=ui.ask("新标题", back=True))
        elif action == "archive":
            self.change(identifier, archived=not row["archived"])
        elif action == "delete" and ui.choose(f"永久删除 {identifier} 及附件？",
                                               [("no", "取消"), ("yes", "删除")], back=True) == "yes":
            self.delete(identifier)
            ui.notice("已删除会话。")
