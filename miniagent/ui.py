"""Small terminal UI: summary transcript, live detail toggle, and Unicode input."""

from datetime import datetime
import json
import os
import sys
import threading
from time import monotonic

from . import __version__
from .activity import Activity
from .budget import add_usage, estimate_tokens, model_observation, usage_counts
from .composer import PendingQueue
from .compact_display import restore_reports, count_line
from .input import ActionEvent, SlashCompleter, TurnPaused, help_text
from .transcript import TextRecord, Transcript, search_records, usage_label, usage_statistics
from .messages import PHASE_CONFIRMED_NOTICE, PHASE_UNCONFIRMED_NOTICE
from .presentation import ToolRecord, terminal_text, tool_fragments, preview_args, tool_arguments
from .inline_markup import AssistantStreamFilter
from .security import StreamRedactor
from .reply import thought

HELP = help_text()
STYLES = {
    'tool.running': 'ansiyellow', 'tool.success': 'ansigreen bold',
    'tool.error': 'ansired bold', 'tool.muted': 'ansibrightblack',
    'tool.command': 'bold', 'diff.add': 'ansigreen', 'diff.remove': 'ansired',
    'diff.header': 'ansicyan', 'user': 'bg:#34373d #e5e7eb', 'divider': 'ansibrightblack', 'notice': 'ansibrightblack',
    'error': 'ansired', 'heading': 'bold', 'toolbar': 'reverse',
    'path': '#89b4fa', 'session-title': '#cba6f7', 'md.code': '#7dcfff', 'md.link': '#70a5fd underline',
    'md.h1': '#ffb86c bold', 'md.h2': '#e5a567 bold', 'md.h3': '#e5c07b bold',
    'md.strong': '#ff8080 bold', 'md.lead': '#ffb86c bold', 'md.emphasis': '#c4a7e7 italic',
    'md.list': '#e5c07b', 'md.header': 'bold',
    'input': 'bg:#34373d #e5e7eb', 'input.paste': 'bg:#34373d ansicyan', 'input.prompt': 'ansicyan bold',
    'pending.title': 'ansiyellow', 'pending': '#a1a8b3',
    'thought': '#a1a8b3', 'thought.title': '#b4a1df bold', 'fold': '#8299b8',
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
        'md.code': '36', 'md.link': '4;34', 'md.header': '1',
        'md.h1': '1;33', 'md.h2': '1;33', 'md.h3': '1;33',
        'md.strong': '1;91', 'md.lead': '1;33', 'md.emphasis': '3;35', 'md.list': '33', 'reconnect': '1;33'}


class Terminal(Transcript):
    browser = False

    @property
    def has_status_bar(self):
        return self.browser or self.editor is not None

    detached = exit_requested = False
    release = attachment = running_command = policy = sync_viewer = inbox = live_card = None
    draft = ""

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
        self.turn_usage_provider = None
        self.usage_provider = None
        self.threshold_provider = None
        self.context_provider = None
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
        self._header = provider, model, workspace, session_title or '新会话', saving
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
        if self.inbox and self.inbox.status:
            title = self.inbox.status + " · " + title
        directory = os.path.basename(os.path.normpath(workspace)) or str(workspace)
        fields = [self._safe(' '.join(value.split())) for value in
                  (f'{provider}/{model}', directory, title, self.approval)]
        if self.sudo and self.sudo.label:
            fields[-1] += ' ' + self.sudo.label
        return session_line(columns, *fields, saving, self.policy.label if self.policy else '')

    @staticmethod
    def _input_lexer():
        from prompt_toolkit.lexers import SimpleLexer
        return SimpleLexer('class:input')

    def statistics(self, *, include_compression=False, columns=None):
        context = '上下文占用未知'
        if self.context_provider is not None:
            used, window = self.context_provider()
            context = f'上下文 ≈{used:,}/{window:,}（{used / window:.1%}）'
            threshold = self.threshold_provider() if self.threshold_provider else None
            if threshold is not None:
                context += f' · 距自动压缩 ≈{max(0, threshold - used):,} tokens'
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

    def begin_request(self):
        with self._lock:
            self._group += 1
            self._had_summary = False
            self.summary_record = None
            self._request_start_index = len(self.events)
            self._reply_seconds = None
            self.request_started = monotonic()
            self.activity.reset('正在准备请求')
            self._changed()
            self.summary_redactor = AssistantStreamFilter(self.redact)

    def end_request(self):
        with self._lock:
            self.activity.reset()
            self.thinking = False
            if self.request_started is not None:
                summary_time = self.summary_record.elapsed if self.summary_record else 0
                self._reply_seconds = max(0, monotonic() - self.request_started - (summary_time or 0))
                if self.stream_record is not None:
                    self.stream_record.elapsed = self._reply_seconds
            self.request_started = None
            self._had_summary = bool(self.summary_record and self.summary_record.text.strip())
            self.summary_record = self.summary_redactor = None
            self._changed()
            return self._reply_seconds

    def set_thinking(self, active):
        with self._lock:
            self.thinking = active
            if not active:
                self.finish_summary()
            self._changed()

    def reasoning_delta(self, part):
        self.summary_delta(part, full=True)

    def summary_delta(self, part, *, full=False):
        with self._lock:
            if self.summary_record and self.summary_record.full != full:
                if not full:
                    return
                self.summary_record.text = ''
                self.summary_record.full = True
                self.summary_redactor = AssistantStreamFilter(self.redact)
            if self.summary_record is None:
                self.summary_record = self._summary_record(full=full)
                self.events.insert(self._request_start_index, self.summary_record)
            self.summary_record.text += self._safe(self.summary_redactor.feed(part))
            self._changed()

    def finish_summary(self, canonical=None, *, interrupted=False, full=False):
        with self._lock:
            if self.request_started is None:
                return
            if self.summary_record is None:
                if not canonical:
                    return
                self.summary_record = self._summary_record()
                self.events.insert(self._request_start_index, self.summary_record)
            record = self.summary_record
            if canonical:
                record.full = full
                record.text = self._assistant_text(canonical)
            record.interrupted |= interrupted
            if record.elapsed is None:
                if not canonical and not interrupted:
                    record.text += self._safe(self.summary_redactor.feed('', final=True))
                record.elapsed = monotonic() - self.request_started
                if self.editor is None:
                    self._write(list(record.fragments(self.detailed or record.expanded)))
            self._changed()
            return record.elapsed

    def stream(self, fragment):
        self.check_cancelled()
        self.finish_summary()
        with self._lock:
            if not self.streaming:
                self.streaming = True
                self.stream_redactor = AssistantStreamFilter(self.redact)
                self.stream_record = TextRecord('', markdown=True, elapsed=self._reply_seconds)
                if self._stream_tools:
                    first = next(i for i, event in enumerate(self.events)
                                 if isinstance(event, ToolRecord) and event.streaming)
                    self.events.insert(first, self.stream_record)
                else:
                    self.events.append(self.stream_record)
            text = self._safe(self.stream_redactor.feed(fragment))
            self.stream_record.update_reply(self.stream_record.text + text)
            self._changed()
        if self.editor is None:
            self._write([('', text)])

    def reconcile_preview(self, content):
        """Replace the provisional Responses text without flushing partial secrets."""
        with self._lock:
            if self.stream_record is not None:
                if content:
                    self.stream_record.update_reply(self._assistant_text(content) + '\n\n')
                    self.stream_record.body_tokens = estimate_tokens(self.stream_record.text[:-2])
                else:
                    self.events[:] = [e for e in self.events if e is not self.stream_record]
                self.streaming, self.stream_redactor, self.stream_record = False, None, None
                self._changed()
            elif content:
                self.stream(content)
                self.end_stream()

    def end_stream(self, *, interrupted=False):
        with self._lock:
            if not self.streaming:
                return
            record = self.stream_record
            text = (record.finalize_interrupted(self.events) if interrupted
                    else record.finalize_stream(self._safe(self.stream_redactor.feed('', final=True))))
            self.streaming, self.stream_redactor, self.stream_record = False, None, None
            self._changed()
        if self.editor is None and text:
            self._write([('', text)])
            if self.detailed:
                self._write([self._body_count(record)])

    @property
    def preview(self):
        return self.editor is not None

    def tool_stream(self, update):
        """Show a display-only tool call while its arguments are still arriving."""
        # Plain output cannot update a printed record in place. It keeps the
        # existing behavior of showing the call only after validation.
        if not self.preview or not isinstance(update, dict):
            return
        index, name, arguments = update.get('index'), update.get('name'), update.get('arguments')
        if type(index) is not int or not isinstance(name, str) or not isinstance(arguments, str):
            return
        self.finish_summary()
        with self._lock:
            previous = self._stream_tool_raw.get(index, '')
            redactor = self._stream_tool_redactors.get(index)
            safe_arguments = self._stream_tool_arguments.get(index, '')
            if redactor is None or not arguments.startswith(previous):
                redactor, safe_arguments, delta = StreamRedactor(self.redact), '', arguments
            else:
                delta = arguments[len(previous):]
            if delta:
                safe_arguments += redactor.feed(delta)
            self._stream_tool_raw[index] = arguments
            self._stream_tool_arguments[index] = safe_arguments
            self._stream_tool_redactors[index] = redactor
            record = self._stream_tools.get(index)
            if record is None and not (name or safe_arguments):
                return
            parsed = preview_args(name, safe_arguments)
            if record is None:
                record = ToolRecord(self._safe(name or '工具调用'), self.redact.value(parsed))
                record.group = self._group
                record.streaming = True
                self._stream_tools[index] = record
                self.events.append(record)
            else:
                record.name = self._safe(name or record.name)
                record.args = self.redact.value(parsed)
            record.preview_arguments = self._safe(safe_arguments)
            record.call_id = update.get("id")
            record.link_poll(self._job_records)
            self._changed()

    def discard_tool_stream(self, *, keep_ids=(), interrupted=False):
        """Keep matching previews for execution or mark interrupted ones in place."""
        with self._lock:
            if not self._stream_tools and not self._stream_tool_raw:
                return
            for index, record in list(self._stream_tools.items()):
                if record.call_id in keep_ids:
                    continue
                if interrupted:
                    record.interrupted = True
                    record.streaming = False
                else:
                    self.events[:] = [event for event in self.events if event is not record]
                del self._stream_tools[index]
            self._stream_tool_raw.clear()
            self._stream_tool_arguments.clear()
            self._stream_tool_redactors.clear()
            self._changed()

    def tool(self, name, arguments=None, *, call_id=None):
        arguments = tool_arguments(arguments) if arguments is not None else {}
        with self._lock:
            index = next((i for i, r in self._stream_tools.items() if call_id and r.call_id == call_id), None)
            if index is None:
                self.current_tool = ToolRecord(self._safe(name), self.redact.value(arguments), group=self._group)
                self.events.append(self.current_tool)
            else:
                self.current_tool = self._stream_tools.pop(index)
                self.current_tool.name = self._safe(name)
                self.current_tool.args = self.redact.value(arguments)
                self.current_tool.streaming = False
                self.current_tool.preview_arguments = ""
            self.current_tool.call_id, self.current_tool.round_number = call_id, self.current_round
            self.current_tool.link_poll(self._job_records)
        followup = name in {'poll_command', 'cancel_command'}
        job_id = arguments.get('job_id')
        linked = followup and isinstance(job_id, str) and job_id in self._job_records
        self.current_tool.compact_hidden = linked and (name == 'cancel_command' or self.current_tool.is_wait_only())
        if followup and self._processes is not None:
            self._track_job(job_id)
        self._changed()
        if self.editor is None and (self.detailed or not linked):
            if not followup:
                if self._plain_group not in (None, self._group):
                    self._write([('class:notice', '────────────\n')])
                self._plain_group = self._group
            self._write(tool_fragments(self.current_tool, detailed=self.detailed))

    def _store_tool_result(self, record, result, content=None):
        record.result = self.redact.value(result)
        if content is None:
            content = json.dumps(record.result, ensure_ascii=False)
        projected = model_observation({"content": content}, record.name)
        record.result_tokens = estimate_tokens(projected["content"])
        record.live_status = None
        if result.get('complete'):
            record.status_provider = None
        job_id = record.result.get('job_id')
        if not isinstance(job_id, str) or 'complete' not in result:
            record.compact_hidden = False
            return None
        if record.name == 'run_command':
            self._job_records[job_id] = record
            return None
        original = self._job_records.get(job_id)
        if original is None:
            return None
        record.linked_poll = record.name == 'poll_command'
        record.compact_hidden = not record.linked_poll or record.is_wait_only()
        record.status_provider = None
        original.poll_tokens += record.result_tokens
        latest = record.result.copy()
        if not (latest.get('output') or latest.get('output_tail')):
            latest.pop('output', None)
        else:
            latest.setdefault('output_tail', '')
        previous = original.latest_result or original.result or {}
        original.latest_result = {**previous, **latest}
        original.live_status = None
        if result['complete']:
            original.status_provider = None
        return original

    def result(self, result, *, elapsed=None, timing=None):
        with self._lock:
            if self.current_tool is None:
                self.current_tool = ToolRecord('tool', {})
                self.events.append(self.current_tool)
            record = self.current_tool
            record.timing(timing or {})
            record.elapsed = elapsed
            original = self._store_tool_result(record, result)
            self.current_tool = None
            self._changed()
        if self.editor is None:
            if self.detailed or not record.compact_hidden:
                self._write([*tool_fragments(record, detailed=self.detailed, interactive=False), ('', '\n')])
            elif original is not None and result.get('complete'):
                self._write([*tool_fragments(original, interactive=False), ('', '\n')])

    def _track_job(self, job_id):
        if not isinstance(job_id, str):
            return
        with self._lock:
            if self._cancel_event is not None and self._cancel_event.job_ids is not None:
                self._cancel_event.job_ids.add(job_id)
            if self.current_tool is not None and self._processes is not None:
                manager = self._processes
                if self.current_tool.name == 'run_command':
                    self.current_tool.status_provider = lambda: self._command_status(manager, job_id)
                else:
                    self.current_tool.status_provider = lambda: manager.display_status(job_id)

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
        if self.approval == 'read-only':
            return False
        if self.approval == 'trust' or rememberable and rule in self.approval_rules:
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
            if self.detached:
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
        return self.interactive_action(action, client, processes, allow_input,
                                       lambda: ensure_app(self, STYLES if self.color else {}))

    def interactive_action(self, action, client, processes, allow_input, start_ui):
        event = ActionEvent()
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
            if client is not None and hasattr(client, 'cancel'):
                client.cancel()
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
            result = action()
            self.check_cancelled()
            if allow_input:
                # Standalone actions (notably /compact) hand queued text to read().
                # Keep the composer withdrawable until the grace period ends.
                self._pending_queue.take_ready(self.check_cancelled, consume=False)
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
                if client is not None:
                    client.cancel_event = None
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
        return read_plain(self.tty)
