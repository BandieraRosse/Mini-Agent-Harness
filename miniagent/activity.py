"""Transient activity indicators. Progress contains counts, never response bodies."""
from contextlib import contextmanager
from time import monotonic


class Activity:
    def __init__(self, on_change=None):
        self._on_change = on_change
        self.reset()

    def bind(self, on_change):
        self._on_change = on_change

    def _notify(self):
        if self._on_change is not None:
            self._on_change()

    def reset(self, phase='', *, sent=0, retry_until=0, reconnecting=False):
        self.started = monotonic()
        self.last_delta = self.started
        self.tracking = False
        self.sent = sent
        self.received = self.units = 0
        self.retry_until = retry_until
        self.reconnecting = reconnecting
        self.service_wait = False
        self.phase = phase

    def attempt(self, sent=0, *, reconnect_attempt=0):
        if reconnect_attempt > 0:
            self.reset(f'正在重连（第 {reconnect_attempt} 次尝试）', sent=sent, reconnecting=True)
        else:
            self.reset('正在等待模型响应', sent=sent)
        self.tracking = True
        self._notify()

    def retry(self, number, limit, delay, status=None):
        reason = f'HTTP {status}' if status else '请求中断'
        started = monotonic()
        self.reset(f'{reason} · {number}/{limit}', retry_until=started + delay)
        self.started = started
        self._notify()

    def reconnect(self, number, delay, reason='网络连接中断', *, service=False):
        started = monotonic()
        prefix = '服务繁忙' if service else '网络波动'
        self.reset(f'{prefix}，持续重连（{reason} · 第 {number} 次）',
                   retry_until=started + delay, reconnecting=True)
        self.service_wait = service
        self.started = started
        self._notify()

    def waiting_tail(self):
        if self.phase != '正在等待响应收尾':
            self.tracking = False
            self.phase = '正在等待响应收尾'
            self.reconnecting = False
            self._notify()

    def receive(self, size):
        previous = self.received
        self.received = size
        recovered = bool(size and self.reconnecting)
        if recovered:
            self.reconnecting = False
            if self.phase.startswith('正在重连'):
                self.phase = '正在等待模型响应'
        if (not previous and size) or recovered:
            self._notify()

    def delta(self, kind, part):
        if kind not in PHASES or not isinstance(part, str) or not part:
            return
        from .budget import token_units
        previous_phase, previous_units = self.phase, self.units
        self.reconnecting = False
        self.last_delta = monotonic()
        self.units += token_units(part)
        self.phase = PHASES[kind]
        if self.phase != previous_phase or not previous_units:
            self._notify()

    def label(self):
        if self.retry_until:
            wait = max(0, self.retry_until - monotonic())
            if self.reconnecting:
                return f'{self.phase} · {wait:.1f}s 后重试（恢复后自动继续）· Esc 暂停'
            return f'{self.phase} · {wait:.1f}s 后重试 · Esc 暂停'
        now = monotonic()
        parts = [self.phase, f'{int(now - self.started)}s']
        quiet = int(now - self.last_delta)
        if self.tracking and quiet >= 120:
            reason = '无新增输出' if self.units else '未见首个输出'
            parts.append(f'{quiet}s {reason} · Esc 暂停')
        if self.sent:
            parts.append('↑ ' + byte_count(self.sent))
        if self.received:
            parts.append('↓ ' + byte_count(self.received))
        if self.units:
            parts.append(f'≈{(self.units + 5) // 6:,} tokens')
        if self.reconnecting and quiet < 120:
            parts.append('Esc 暂停')
        return ' · '.join(parts)


PHASES = dict.fromkeys(('reasoning_content', 'reasoning_summary', 'response.reasoning_text.delta',
                        'response.reasoning_summary_text.delta'), '正在思考')
PHASES.update(dict.fromkeys(('tool', 'response.function_call_arguments.delta',
                            'response.custom_tool_call_input.delta'), '正在生成工具调用'))
PHASES.update(dict.fromkeys(('content', 'refusal', 'response.output_text.delta',
                            'response.refusal.delta'), '正在生成回复'))


def byte_count(size):
    if size < 1024:
        return f'{size} B'
    if size < 1024**2:
        return f'{size / 1024:.1f} KiB'
    if size < 1024**3:
        return f'{size / 1024**2:.2f} MiB'
    return f'{size / 1024**3:.2f} GiB'


def bind_activity(ui, on_change):
    activity = getattr(ui, 'activity', None)
    if isinstance(activity, Activity):
        activity.bind(on_change)


@contextmanager
def phase(ui, label):
    activity = getattr(ui, 'activity', None)
    if isinstance(activity, Activity):
        activity.reset(label)
        ui._changed()
    try:
        yield
    finally:
        if isinstance(activity, Activity):
            activity.reset()
            ui._changed()


def command_times(result, running, detailed):
    if result.get("timeout") is not None and (running or detailed):
        yield f"总时限 {result['timeout']:g}s"
    if result.get("status") == "running" and result.get("remaining") is not None:
        yield f"剩余 {result['remaining']:g}s"
        if result.get("quiet_seconds", 0) >= 30:
            yield f"{result['quiet_seconds']}s 无新输出"


def footer_state(ui):
    if ui._stopping:
        return '正在停止…'
    if ui._approval:
        return '等待审批'
    if ui._busy and getattr(ui.activity, 'reconnecting', False):
        return '等待服务恢复（持续重连中）' if ui.activity.service_wait else '等待网络恢复（持续重连中）'
    if ui._busy and ui.activity.phase:
        return '执行中'
    if ui._busy:
        tool = ui.current_tool
        if tool and tool.name == 'poll_command':
            return '正在等待后台任务'
        return '正在执行工具' if tool else '正在请求模型'
    return '等待输入'


def activity_label(ui):
    if not ui._busy or ui._approval or ui._stopping:
        return ''
    if ui._pending_queue.waiting:
        return '等待追加输入确认'
    if ui.activity.phase:
        return ui.activity.label()
    if tool := ui.current_tool:
        if tool.name == 'poll_command':
            return '正在等待后台任务'
        if tool.name == 'run_command':
            return '正在执行命令'
        return f'正在执行工具 · {tool.name}'
    if ui.thinking:
        return '正在思考'
    if ui.streaming:
        return '正在生成回复'
    return ''
