"""Action-scoped terminal work. Only the session owner drains state changes."""
import threading


class ActionEvent(threading.Event):
    keep_jobs = False
    job_ids = None

    def __init__(self, client=None):
        super().__init__()
        self.client = client
        self._pending = {}
        self._workers = []
        self.switching_model = False
        self.media_reserved = 0

    def cancel_jobs(self, manager):
        if self.job_ids is None:
            manager.cancel_all()
        else:
            for identifier in self.job_ids:
                manager.cancel(identifier, observe=False)

    def defer(self, ui, name, operation):
        with ui._lock:
            self._pending[name] = operation
            if name == '/model':
                ui.notice('/model 已预约，从下一次模型调用生效，不打断当前请求。')
            else:
                ui.notice(f'{name} 已预约，将在下次请求准备时或任务正常结束时执行。')

    def start(self, ui, name, operation):
        # Send/cancel must not wait behind the very command they mean to affect.
        def worker():
            try:
                operation()
            except KeyboardInterrupt:
                ui.notice(f'{name} 已中断，请核对结果。')
            except (ValueError, OSError, RuntimeError) as error:
                ui.error(f'{name}：{error}')
        self._workers = [t for t in self._workers if t.is_alive()]
        if len(self._workers) >= 8:
            raise ValueError('正在处理其他本地操作，请稍后再试。')
        thread = threading.Thread(target=worker, name='terminal' + name, daemon=True)
        thread.start()
        self._workers.append(thread)

    def bind_client(self, client, session):
        """Keep Esc wired to the replacement client, including during compaction."""
        from .responses import sync_cache_key
        if self.client is not None:
            self.client.cancel_event = None
        client.cancel_event = self
        self.client = client
        sync_cache_key(client, session)

    def drain(self, ui, *, model_only=False):
        with ui._lock:
            if model_only:
                pending = {'/model': self._pending.pop('/model')} if '/model' in self._pending else {}
            else:
                pending, self._pending = self._pending, {}
        # Always prepare settings before an explicitly requested compression.
        compact = pending.pop('/compact', None)
        if compact:
            pending['/compact'] = compact
        for name, operation in pending.items():
            ui.check_cancelled()
            try:
                operation()
            except (OSError, ValueError, RuntimeError) as error:
                ui.error(f'{name}：{error}')
        return bool(pending)

    def run(self, ui, action, allow_input):
        success = False
        try:
            result = action()
            ui.check_cancelled()
            if allow_input:
                self.drain(ui)
                # Standalone actions hand the remaining prompts to read().
                ui._pending_queue.take_ready(ui.check_cancelled, consume=False)
            success = True
            return result
        finally:
            self.finish(ui, success)

    def finish(self, ui, success):
        with ui._lock:
            ui._accept_followups = False
            if ui._pending_queue.media:
                ui._pending_queue.media.clear()
                ui.notice('已移除未随消息提交的附件。')
        for thread in self._workers:
            thread.join()
        if success and not self.is_set():
            self.drain(ui)
        elif self._pending:
            ui.notice('任务已中断，未执行预约：' + '、'.join(self._pending))
            self._pending.clear()


def model_pending(ui):
    event = getattr(ui, '_cancel_event', None)
    if not isinstance(event, ActionEvent):
        return False
    with ui._lock:
        return '/model' in event._pending


def before_request(ui, *, model_only=False):
    event = getattr(ui, '_cancel_event', None)
    return isinstance(event, ActionEvent) and event.drain(ui, model_only=model_only)
