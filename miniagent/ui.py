"""Small terminal UI: summary transcript, live detail toggle, and Unicode input."""

from datetime import datetime
import os
import sys
import threading
from time import monotonic

from . import __version__
from .activity import Activity
from .budget import add_usage, estimate_tokens, usage_counts
from .composer import PendingQueue
from .compact_display import restore_reports, count_line
from .input import ActionEvent, SlashCompleter, TurnPaused, help_text
from .terminal_stream import LiveTranscript
from .transcript import TextRecord, search_records, usage_label, usage_statistics
from .messages import PHASE_CONFIRMED_NOTICE, PHASE_UNCONFIRMED_NOTICE
from .presentation import terminal_text
from .reply import thought

HELP = help_text()
STYLES = {
    'tool.running': 'ansiyellow', 'tool.success': 'ansigreen bold',
    'tool.error': 'ansired bold', 'tool.muted': 'ansibrightblack',
    'tool.command': 'bold', 'diff.add': 'ansigreen', 'diff.remove': 'ansired',
    'diff.header': 'ansicyan', 'user': 'bg:#34373d #e5e7eb', 'divider': 'ansibrightblack', 'notice': 'ansibrightblack',
    'error': 'ansired', 'heading': 'bold', 'toolbar': 'reverse',
    'tab': '#b4bdce', 'tab-active': 'bg:#94e2d5 #18242b bold',
    'path': '#89b4fa', 'session-title': '#cba6f7', 'md.code': '#7dcfff', 'md.link': '#70a5fd underline',
    'md.h1': '#ffb86c bold', 'md.h2': '#e5a567 bold', 'md.h3': '#e5c07b bold',
    'md.strong': '#ff8080 bold', 'md.lead': '#ffb86c bold', 'md.emphasis': '#c4a7e7 italic',
    'md.list': '#e5c07b', 'md.header': 'bold', 'md.math': '#94e2d5',
    'goal': '#a6e3b5 bold', 'goal.rest': '#f2c97d', 'goal.time': '#c5cddb nobold',
    'input': 'bg:#34373d #e5e7eb', 'input.paste': 'bg:#34373d ansicyan', 'input.prompt': 'ansicyan bold',
    'pending.title': 'ansiyellow', 'pending': '#a1a8b3',
    'thought': '#a1a8b3', 'thought.title': '#b4a1df bold', 'fold': '#8299b8',
    'spinner': '#64d4ff bold', 'spinner.tool': '#5bdcba bold', 'spinner.wait': '#cba6f7 bold',
    'compact': '#8da8cc bold', 'reconnect': '#e5c07b bold', 'usage': 'ansibrightblack', 'stats': 'ansicyan',
    'update.box': 'bg:#34373d #e5e7eb', 'update.border': 'bg:#34373d #6b7888', 'update.title': 'bg:#34373d #9adcec bold', 'update.version': 'bg:#34373d #e5e7eb bold',
    'update.stage': 'bg:#34373d #e5e7eb bold', 'update.accent': 'bg:#34373d #7dcfff bold', 'update.bar.fill': 'bg:#34373d #7dcfff', 'update.bar.done': 'bg:#34373d #a6e3a1',
    'update.bar.warn': 'bg:#34373d #e5c07b', 'update.bar.track': 'bg:#34373d #525866', 'update.pct': 'bg:#34373d #9adcec bold', 'update.muted': 'bg:#34373d #9aa3b2',
    'update.value': 'bg:#34373d #e5e7eb', 'update.warn': 'bg:#34373d #e5c07b bold', 'update.ok': 'bg:#34373d #a6e3a1 bold',
    'completion-menu.completion': 'bg:#34373d #e5e7eb',
    'completion-menu.meta.completion': 'bg:#34373d #a1a8b3',
    'completion-menu.completion.current': 'bg:#9adcec #17212b bold noreverse',
    'completion-menu.meta.completion.current': 'bg:#9adcec #17212b bold',
}
ANSI = {'tool.running': '33', 'tool.success': '32', 'tool.error': '31',
        'tool.muted': '2', 'tool.command': '1', 'diff.add': '32',
        'diff.remove': '31', 'diff.header': '36', 'user': '36',
        'notice': '2', 'error': '31', 'heading': '1', 'path': '36',
        'md.code': '36', 'md.link': '4;34', 'md.header': '1', 'md.math': '36',
        'md.h1': '1;33', 'md.h2': '1;33', 'md.h3': '1;33',
        'md.strong': '1;91', 'md.lead': '1;33', 'md.emphasis': '3;35', 'md.list': '33', 'reconnect': '1;33'}


class Terminal(LiveTranscript):
    browser = False

    @property
    def has_status_bar(self):
        return self.browser or self.editor is not None

    detached = exit_requested = False
    release = attachment = running_command = policy = sync_viewer = inbox = live_card = None
    draft = ""
    _task_result = None
    _pending_update = None
    _update_checked_manually = False

    def __init__(self, redact, *, approval='trust', plain=False, attachment=None):
        self.redact, self.approval = redact, approval
        self.approval_rules = set()
        self.sudo = None
        self.attachment = attachment
        self.tty = bool(attachment) or sys.stdin.isatty()
        self.color = (bool(attachment) or sys.stdout.isatty()) and not os.environ.get('NO_COLOR') and not plain
        self.editor = None
        self.detailed = False
        self.events = []
        self._history_generation = 0
        self.current_tool = None
        self._group = 0
        self._plain_group = None
        self._fragment_width = None
        self._stream_tools = {}
        self._stream_tool_raw = {}
        self._stream_tool_arguments = {}
        self._stream_tool_redactors = {}
        self.summary_record = None
        self._had_summary = False
        self._request_start_index = 0
        self._reply_seconds = None
        self.request_started = None
        self.thinking = False
        self.summary_redactor = None
        self.stream_record = None
        self.stream_redactor = None
        self.streaming = False
        self.local_usage = {}
        self.goal_provider = lambda: None
        self.turn_usage_provider = self.usage_provider = None
        self.compaction_count = lambda: 0
        self.window_provider = self.context_provider = None
        self._header = None
        self._startup_events = 0
        self._app = None
        self._lock = threading.RLock()
        self.activity = Activity()
        self._cancel_event = None
        self._approval = None
        self._stopping = False
        self._scroll_line = None
        self._fragments_cache = None
        self.completer = None
        self._ui_thread = None
        self._ui_ready = threading.Event()
        self._ui_error = None
        self._request = None
        self._busy = False
        self._action_started_at = None
        self._accept_followups = False
        self._pending_inputs = []
        self._pending_queue = PendingQueue(self._lock, lambda: self._pending_inputs,
                                           lambda v: setattr(self, '_pending_inputs', v), self._changed)
        self._paste_store = None
        self._cancel = None
        self._closed = False
        self.command_output_start = self._exit_status = None
        self._processes = None
        self._job_records = {}
        if self.tty and not plain:
            try:
                from prompt_toolkit import PromptSession
                from prompt_toolkit.history import InMemoryHistory
                from prompt_toolkit.styles import Style
                self.completer = SlashCompleter()
                # Supplies terminal devices and in-memory history. Its prompt
                # application is never run; terminal_app owns all rendering.
                streams = dict(input=attachment.input, output=attachment.output) if attachment else {}
                self.editor = PromptSession(
                    **streams,
                    multiline=True, history=InMemoryHistory(),
                    style=Style.from_dict(STYLES if self.color else {}),
                    show_frame=True,
                )
                from prompt_toolkit.layout.controls import BufferControl
                for window in self.editor.app.layout.find_all_windows():
                    if isinstance(window.content, BufferControl) and window.content.buffer is self.editor.default_buffer:
                        window.style = 'class:input'
            except ImportError:
                self.notice('增强交互需要 prompt-toolkit：python -m pip install .；当前使用普通输入。')

    def _safe(self, text):
        return terminal_text(self.redact(text))

    def set_header(self, workspace, provider, model, *, save, session_title=None):
        initial = self._header is None
        saving = '开启' if save else '关闭'
        self._header = provider, model, workspace, session_title or '', saving
        if self.editor is None and initial:
            self.print(f'MiniAgent {__version__} · {provider}/{model}', '36')
            self.notice(f'目录: {workspace} | 权限: {self.approval} | 保存: {saving}')
        elif self._app is not None:
            self._app.invalidate()

    def mark_startup(self):
        """Startup hints can be present before the first interactive request."""
        self._startup_events = len(self.events)

    def show_welcome(self):
        return not self._history_generation and len(self.events) <= self._startup_events

    def session_status(self, columns):
        if self._header is None:
            return []
        from .terminal_layout import session_line
        provider, model, workspace, title, saving = self._header
        directory = os.path.basename(os.path.normpath(workspace)) or str(workspace)
        fields = [self._safe(' '.join(value.split())) for value in
                  (f'{provider}/{model}', directory, title or '新会话', self.approval)]
        if self.sudo and self.sudo.label:
            fields[-1] += ' ' + self.sudo.label
        return session_line(columns, fields, saving, self.policy.label if self.policy else '',
                            self.inbox.status if self.inbox else '')

    @staticmethod
    def _input_lexer():
        from prompt_toolkit.lexers import SimpleLexer
        return SimpleLexer('class:input')

    def statistics(self, *, include_compression=False, columns=None):
        context = '上下文占用未知'
        if self.context_provider is not None:
            used, limit = self.context_provider()
            context = f'上下文 ≈{used:,}/{limit:,}（{used / limit:.1%}）'
            context += f' · 已压缩 {self.compaction_count()} 次'
            window = self.window_provider() if self.window_provider else None
            if window is not None:
                context += f' · 距自动压缩 ≈{max(0, limit - used):,} tokens'
                if include_compression:
                    context += f' · 配置窗口 {window:,}'
        totals = self.usage_provider() if self.usage_provider else self.local_usage
        if columns is not None and not include_compression:
            from .terminal_layout import usage_line
            return context + '\n' + usage_line(totals, columns)

        return usage_statistics(context, totals, include_compression)

    def _changed(self):
        self._fragments_cache = None
        if self._app is not None:
            self._app.invalidate()

    def _append(self, record):
        with self._lock:
            self.events.append(record)
            self._changed()

    def _write(self, fragments):
        if self.attachment:
            self.attachment.write(''.join(self._formatted(fragments)))
            return
        for text in self._formatted(fragments):
            try:
                print(text, end='', flush=True)
            except UnicodeEncodeError as error:
                # Respect the caller's stream encoding, including redirected output.
                encoding = getattr(sys.stdout, 'encoding', None) or error.encoding
                safe = text.encode(encoding, 'backslashreplace').decode(encoding)
                print(safe, end='', flush=True)

    def _formatted(self, fragments):
        for style, text in fragments:
            text = self._safe(text)
            color = ANSI.get(style.removeprefix('class:'))
            if color and self.color:
                text = f'\033[{color}m{text}\033[0m'
            yield text

    def print(self, text='', color=None, *, on_exit=False):
        style = {'2': 'notice', '31': 'error', '36': 'user', '33': 'tool.running'}.get(color, '')
        record = TextRecord(self._safe(text).strip('\n') + '\n\n', style)
        self._append(record)
        if self.editor is None:
            self._write([(f'class:{style}', record.text)])
        elif on_exit:
            self._exit_status = (f'class:{style}', record.text)

    def queue_update(self, record):
        with self._lock:
            if not self._update_checked_manually:
                self._pending_update = record

    def dismiss_pending_update(self):
        with self._lock:
            self._update_checked_manually = True
            self._pending_update = None

    def show_pending_update(self):
        with self._lock:
            if not self._pending_update or self._pending_inputs or self._busy or self.streaming:
                return
            if self._approval or self.live_card or self._scroll_line is not None:
                return
            if self.editor is not None:
                if (self._request or {}).get('kind') != 'read':
                    return
                if self._input_buffer.text or self._input_buffer.complete_state:
                    return
            record, self._pending_update = self._pending_update, None
            self._append(record)
        if self.editor is None:
            from shutil import get_terminal_size
            self._write(record.render(enhanced=False, width=get_terminal_size().columns))

    def notice(self, text, *, on_exit=False):
        self.print(f'· {text}', '2', on_exit=on_exit)

    def error(self, text, *, on_exit=False):
        self.print(f'! {text}', '31', on_exit=on_exit)

    def user(self, text):
        self._plain_group = None
        body = self._safe(text)
        record = TextRecord('› ' + body + '\n\n', 'user', body_tokens=estimate_tokens(body), expanded=True)
        self._append(record)
        if self.editor is None:
            self._write(list(self._message_fragments(record)))

    def work_summary(self, elapsed):
        seconds = max(0, round(elapsed))
        minutes, seconds = divmod(seconds, 60)
        duration = f'{minutes}分{seconds:02d}秒' if minutes else f'{seconds}秒'
        row = self.turn_usage_provider() if self.turn_usage_provider else None
        extra = ''
        if row:
            def count(key):
                if key not in row:
                    return '未知'
                return f'{row[key]:,}' + ('+未知' if row.get(key + '_missing') else '')
            extra = f' · 本轮输入 {count("prompt")} · 输出 {count("completion")} tokens'
        self.notice(f'工作用时 {duration} · 结束于 {datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}{extra}')

    def compaction(self, report, **changes):
        with self._lock:
            if 'stats' in changes:
                self.events.append(report)
            for key, value in changes.items():
                setattr(report, key, value)
            if report.done:
                report.expanded = False
            if 'usage' in changes and self.usage_provider is None:
                add_usage(self.local_usage, usage_counts(report.usage))
            self._changed()
        if self.editor is None:
            if 'index' in changes:
                self._write([('class:notice', report.title() + '\n')])
            if report.done:
                self._write(report.fragments(self.detailed, 100))

    def usage(self, usage, *, compact=False, round_number=None):
        counts = usage_counts(usage)
        with self._lock:
            if self.usage_provider is None:
                add_usage(self.local_usage, counts)
            note = ' · 未收到公开摘要' if counts['reasoning'] and not self._had_summary else ''
            self._had_summary = False
            label = usage_label(counts, compact=compact, round_number=self.current_round if round_number is None else round_number)
            text = f'  {label} · {count_line(counts)}{note}\n\n'
            self._append(TextRecord(text, 'notice' if compact else 'usage'))
        if self.editor is None:
            self._write([('class:notice', text)])

    def check_cancelled(self):
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise KeyboardInterrupt()

    def approve(self, operation, details):
        self.check_cancelled()
        original = details
        details = self._safe(details)
        # Never remember a sanitized/redacted command: distinct commands might
        # otherwise collapse to the same display text.
        rememberable = operation == 'shell' and original == details and '[REDACTED]' not in details
        rule = (operation, details)
        with self._lock:
            if self.current_tool is not None:
                self.current_tool.review = details
                self._changed()
            mode = self.approval
            remembered = rememberable and rule in self.approval_rules
        if mode == 'read-only':
            return False
        if mode == 'trust' or remembered:
            if self.editor is None and (self.detailed or self.current_tool is None):
                self._write([('class:tool.muted', details + '\n')])
            return True
        if not self.tty:
            self.notice('非交互模式未授权修改/命令；自动执行需显式使用 --trust。')
            return False
        if self.editor is None:
            self.print(details, '33')
            answer = input('允许执行？[y/N' + ('/a 本会话记住此命令' if rememberable else '') + '] ').strip().lower()
            if answer == 'a' and rememberable:
                self.approval_rules.add(rule)
                return True
            return answer in {'y', 'yes'}
        return self.request_approval(details, rule if rememberable else None)

    def request_approval(self, details, rule=None):
        record = self.current_tool
        if record:
            record.awaiting_approval = True
        try:
            return self._wait_approval(details, rule)
        finally:
            if record:
                record.awaiting_approval = False
                self._changed()

    def _wait_approval(self, details, rule):
        request = {'details': details, 'event': threading.Event(), 'allowed': False,
                   'rule': rule}
        with self._lock:
            self.check_cancelled()
            if self.detached or self.approval == 'read-only':
                return False
            self._approval = request
            self._changed()
        while not request['event'].wait(0.1):
            self.check_cancelled()
        self.check_cancelled()
        return request['allowed']

    def _make_app(self):
        from .terminal_app import build_app
        return build_app(self, STYLES if self.color else {})

    def expand_draft(self, text): return self._paste_store.expand(text) if self._paste_store else text
    def has_ready_pending_inputs(self): return self._pending_queue.has_ready()
    def withdraw_pending_input(self, buffer):
        with self._lock:
            if (not self._busy or not self._accept_followups or self._stopping
                    or self._approval is not None or self._request is not None
                    or buffer.text or buffer.complete_state):
                return False
            return self._pending_queue.withdraw(buffer, self._paste_store)

    def take_pending_inputs(self): return self._pending_queue.take_now()
    def take_ready_pending_inputs(self): return self._pending_queue.take_ready(self.check_cancelled)
    def has_pending_inputs(self): return bool(self._pending_inputs)

    def run_action(self, action, *, client=None, processes=None, allow_input=False):
        if self.editor is None:
            return action()
        from .terminal_app import ensure_app
        if allow_input:
            self._task_result = None
        try:
            result = self.interactive_action(action, client, processes, allow_input,
                                             lambda: ensure_app(self, STYLES if self.color else {}))
        except Exception:
            if allow_input:
                self._task_result = (False, monotonic())
            raise
        # A paused turn or a round limit returns False, not a completed task.
        if allow_input and result is True:
            self._task_result = (True, monotonic())
        return result

    def interactive_action(self, action, client, processes, allow_input, start_ui):
        event = ActionEvent(client)
        self._cancel_event, self._stopping = event, False
        if client is not None:
            client.cancel_event = event
        if processes is not None:
            processes.cancel_event = event
            self._processes = processes
            processes.on_started = self._track_job

        def cancel(*, keep_jobs=False):
            if event.is_set():
                return
            event.keep_jobs = keep_jobs
            event.set()
            self._stopping = True
            if hasattr(event.client, 'cancel'):
                event.client.cancel()
            with self._lock:
                if self._approval is not None:
                    self._approval['event'].set()
                    self._approval = None
                self._pending_queue.wake()
                self._changed()

        self._action_started_at = monotonic()
        self._busy, self._cancel = True, cancel
        self._accept_followups = allow_input
        try:
            start_ui()
            self._changed()
            result = event.run(self, action, allow_input)
            self.check_cancelled()
            return result
        except KeyboardInterrupt:
            cancel()
            if event.keep_jobs:
                raise TurnPaused() from None
            raise
        finally:
            try:
                if event.is_set() and processes is not None and not event.keep_jobs:
                    event.cancel_jobs(processes)
            finally:
                with self._lock:
                    if self.current_tool is not None:
                        self.current_tool.result = {'ok': False, 'error': '操作已中断；检查实际状态后再继续。'}
                        self.current_tool = None
                    self._cancel_event, self._approval, self._cancel = None, None, None
                    self._stopping, self._busy = False, False
                    self._action_started_at = None
                    self.activity.reset()
                    self._accept_followups = False
                    self._changed()
                if event.client is not None:
                    event.client.cancel_event = None
                if processes is not None:
                    processes.cancel_event = None
                    processes.on_started = None
                self._processes = None

    def view_history(self):
        if self.editor is not None:
            from .terminal_app import request_input
            request_input(self, STYLES if self.color else {}, 'view')

    def close(self):
        """Restore the terminal once, after all work has stopped."""
        if self._closed and self._ui_thread is None:
            return
        if self._ui_thread is not None:
            from .terminal_runtime import stop_app
            stop_app(self)
        self._closed = True
        if self.editor is None or self.detached or (self.policy and self.policy.hangup):
            return
        # Only explicit command output or a final status belongs on the main screen.
        if self.command_output_start is not None:
            self._write(self.fragments(self.command_output_start))
        elif self._exit_status is not None:
            self._write([self._exit_status])

    def clear_history(self, *, clear_screen=False):
        with self._lock:
            self.discard_tool_stream()
            self.events.clear()
            self._history_generation += 1
            self._task_result = None
            self._job_records.clear()
            self.current_tool = None
            self._scroll_line = None
            self._changed()
        if clear_screen and self.tty and self.editor is None:
            print('\033[2J\033[H', end='', flush=True)

    def _restore_reply(self, message, records, counts):
        self._group += 1
        summary, full = thought(message, self.thinking_display)
        if isinstance(summary, str) and summary.strip():
            record = self._summary_record(self._assistant_text(summary), full=full)
            record.elapsed = message.get('summary_seconds')
            self.events.append(record)
        # Server-side search (with its lead-in text) runs before the reply it supports.
        self.events.extend(search_records(message, self._safe, self._group))
        if message.get('completion_deferred'):
            self.events.append(TextRecord('必需任务或目标验收尚未完成，曾暂缓最终答复。\n', 'notice'))
        elif message.get('phase_confirmation'):
            self.events.append(TextRecord(PHASE_CONFIRMED_NOTICE + '\n', 'notice'))
        elif message.get('content'):
            body = self._assistant_text(message['content'])
            self.events.append(TextRecord(body + '\n\n', markdown=True, body_tokens=estimate_tokens(body),
                                          elapsed=message.get('reply_seconds')))
        if message.get('phase_missing'):
            self.events.append(TextRecord(PHASE_UNCONFIRMED_NOTICE + '\n', 'notice'))
        self._restore_calls(message, records, counts)
        if counts:
            note = ' · 未收到公开摘要' if counts['reasoning'] and not summary else ''
            self.events.append(TextRecord(f'  {usage_label(counts)} · {count_line(counts)}{note}\n\n', 'usage'))

    def restore(self, messages, session_data=None):
        self.clear_history()
        records = {}
        data = session_data or {}
        self._restore_timer(data)
        reports = restore_reports(data, self._safe)
        usage = data.get("message_usage", {})
        for pos, message in enumerate(messages):
            self.events.extend(reports.get(pos, ()))
            role = message.get('role')
            if role == 'user':
                self._restore_user(message, data.get("turn_usage", {}).get(str(pos)))
            elif role == 'assistant':
                self._restore_reply(message, records, usage.get(str(pos)))
            elif role == 'tool' and message.get('tool_call_id') in records:
                self._restore_result(records[message['tool_call_id']], message)
        self.events.extend(reports.get(len(messages), ()))
        if self.command_output_start is not None:
            self.command_output_start = len(self.events)
        self._changed()
        if self.tty and self.editor is None:
            self._write(self.fragments())

    def show_panel(self, panel):
        from .terminal_app import request_input
        request_input(self, STYLES if self.color else {}, 'panel', f'>_ MiniAgent (v{__version__}) · {panel.title}',
                      panel=panel, index=0, lines=[0])

    def _choose_plain(self, title, options, headings, selected, default):
        self.print(title)
        for index, (_, label) in enumerate(options):
            if index in headings:
                self._write([('class:notice', headings[index] + '\n')])
            self._write([('', f'  {index + 1}. {label}\n')])
        if not self.tty:
            return None
        hint = '留空取消' if selected is None else f'默认 {selected + 1}，输入 0 取消'
        answer = input(f'编号（{hint}） › ').strip()
        if not answer:
            return default if selected is not None else None
        if answer == "0" and selected is not None:
            return None
        if answer.isdecimal() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        raise ValueError('请输入菜单中的编号')

    def choose(self, title, options, *, headings=None, default=None, back=False, picker=None):
        """Small no-side-effect picker; values are explicit choices, Escape cancels."""
        if not options:
            return None
        selected = next((i for i, (value, _) in enumerate(options) if value == default), None)
        headings = {i: self._safe(f'── {text} ──') for i, text in (headings or {}).items()}
        if self.editor is None:
            return self._choose_plain(title, options, headings, selected, default)
        from .terminal_app import request_input
        options = [(value, self._safe(label)) for value, label in options]
        lines = []
        offset = 0
        for i in range(len(options)):
            offset += i in headings
            lines.append(i + offset)
        return request_input(self, STYLES if self.color else {}, 'choose',
                             title, back=back, picker=picker, options=options, index=selected or 0, headings=headings, lines=lines)

    def ask(self, label, *, secret=False, back=False):
        # Configuration values never enter conversation or input history.
        if self.editor:
            from .terminal_app import request_input
            return request_input(self, STYLES if self.color else {}, 'ask', label, secret=secret, back=back)
        if secret:
            import getpass
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                try:
                    return getpass.getpass(label + ' › ').strip()
                except getpass.GetPassWarning:
                    raise ValueError('Hidden key input requires an interactive terminal') from None
        return input(label + ' › ').strip()

    def read(self):
        with self._lock:
            if self._pending_inputs:
                return self._pending_queue.pop_first()
        if self.editor:
            from .terminal_app import request_input
            return request_input(self, STYLES if self.color else {}, 'read')
        from .input import read_plain
        self.show_pending_update()
        return read_plain(self.tty)
