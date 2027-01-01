"""Render history independently of the terminal input loop."""
import json
from dataclasses import dataclass, field
from time import monotonic

from .activity import byte_count
from .budget import estimate_tokens
from .change_tracker import ChangeSummary
from .tool_groups import Fold, grouped
from .compact_display import CompactMessage, CompactRecord, CompactSection, count_line
from .inline_markup import sanitize_inline_markup
from .markdown_display import markdown_fragments
from .presentation import SEARCH_PROGRESS, ToolRecord, poll_summary, search_note_record, tool_arguments, tool_fragments, _clip
from .prompts import runtime_notice
from .mailbox import restored
from .tables import plain_table, preview_rows


def format_duration(seconds):
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f'{hours}h{minutes:02d}m{secs:02d}s'
    if minutes:
        return f'{minutes}m{secs:02d}s'
    return f'{secs}s'


def usage_values(totals):
    def count(key, source):
        value = f"{source.get(key, 0):,}"
        return value + '+未知' if source.get(key + '_missing') else value

    def total(source):
        value = source.get('prompt', 0) + source.get('completion', 0)
        missing = source.get('prompt_missing') or source.get('completion_missing')
        return f"{value:,}" + ('+未知' if missing else '')

    values = {'total': total(totals),
              'input': f"{count('prompt', totals)}（含缓存 {count('cached', totals)}）",
              'output': f"{count('completion', totals)}（含推理 {count('reasoning', totals)}）"}
    if 'sent_bytes' in totals:
        sent, received = totals['sent_bytes'], totals.get('received_bytes', 0)
        values['traffic'] = f'{byte_count(sent + received)}（↑ {byte_count(sent)} · ↓ {byte_count(received)}）'
    compact = totals.get('compression', {})
    values['compression'] = f"输入 {count('prompt', compact)} · 输出 {count('completion', compact)}"
    return values


def usage_statistics(context, totals, include_compression):
    values = usage_values(totals)
    label = '自恢复起累计' if totals.get('partial_history') else '本会话累计'
    line = f"{label} {values['total']} · 输入 {values['input']}· 输出 {values['output']}"
    if 'traffic' in values:
        line += ' · 流量 ' + values['traffic']
    if include_compression:
        line += '\n其中压缩请求 · ' + values['compression']
    return context + '\n' + line


def usage_label(counts=None, *, compact=False, round_number=None):
    if compact:
        return '压缩请求用量'
    number = round_number if type(round_number) is int else (
        counts.get('round') if isinstance(counts, dict) else None
    )
    if type(number) is int and number > 0:
        return f'第 {number} 轮 · 本次请求用量'
    return '本次请求用量'


@dataclass
class TextRecord:
    text: str
    style: str = ''
    markdown: bool = False
    body_tokens: int | None = None
    elapsed: float | None = None
    expanded: bool = False
    interrupted: bool = False
    _rendered_source: tuple | None = field(default=None, init=False, repr=False)
    _rendered: list = field(default_factory=list, init=False, repr=False)

    def __post_init__(self):
        if self.markdown:
            self.expanded = self.long_input()

    def update_reply(self, text):
        was_long = self.long_input()
        self.text = text
        if not was_long:
            self.expanded = self.long_input()

    def finalize_stream(self, tail):
        text = tail + '\n\n'
        self.update_reply(self.text + text)
        self.body_tokens = estimate_tokens(self.text[:-2])
        return text

    def finalize_interrupted(self, events):
        """Preserve already-redacted text without flushing a partial secret tail."""
        if not self.text.strip():
            events[:] = [event for event in events if event is not self]
            return ''
        suffix = '' if self.text.endswith('\n\n') else ('\n' if self.text.endswith('\n') else '\n\n')
        if suffix:
            self.update_reply(self.text + suffix)
        self.interrupted = True
        self.body_tokens = estimate_tokens(self.text.strip())
        return suffix

    def has_band(self):
        return self.style == 'user' and self.body_tokens is not None

    def long_input(self):
        return (self.has_band() or self.markdown) and (len(self.text) > 400 or self.text.count('\n') > 9)

    def render(self, *, enhanced, live=False, width=100, markdown_mode='basic'):
        if not self.markdown or not enhanced:
            yield f'class:{self.style}', self.text
            return
        boundary = self.text.rfind('\n') + 1 if live else len(self.text)
        source = self.text[:boundary]
        key = source, width, markdown_mode
        if self._rendered_source != key:
            self._rendered = list(markdown_fragments(source, width, markdown_mode=markdown_mode))
            self._rendered_source = key
        yield from self._rendered
        if boundary < len(self.text):
            yield '', self.text[boundary:]


@dataclass
class SummaryRecord:
    text: str = ''
    elapsed: float | None = None
    interrupted: bool = False
    full: bool = False
    expanded: bool = False

    def fragments(self, detailed, *, width=100, streaming=False):
        label = '思考过程' if self.full else '思考摘要'
        if self.interrupted:
            label += ' · 已中断'
        if self.elapsed is not None:
            label += f' · {self.elapsed:.2f}s'
        if self.text:
            label += f' · ≈{estimate_tokens(self.text):,} tokens'
        yield 'class:thought.title', f'• {label}\n'
        lines = self.text.rstrip().split('\n') if detailed else preview_rows(
            self.text.strip(), width, edges=True, count=3 if streaming else 1)
        for line in lines:
            yield 'class:thought', '  │ ' + line + '\n'
        yield '', '\n'


@dataclass
class TableRecord:
    rows: list
    expanded: bool = False


def search_records(message, safe, group):
    """Records for a native search: optional lead-in text, then the search card."""
    records = []
    if (lead := message.get("search_lead")) and lead.strip():
        body = safe(sanitize_inline_markup(safe(lead)).strip())
        if body:
            records.append(TextRecord(body + '\n\n', markdown=True, body_tokens=estimate_tokens(body)))
    if "native_search" in message:
        from .native_search import native_records
        records.extend(native_records(message["native_search"], safe, group))
    elif record := search_note_record([safe(note) for note in message.get("search_notes") or ()], group=group):
        records.append(record)
    return records


class Transcript:
    thinking_display = "auto"
    markdown_mode = "basic"
    current_round = None
    _task_base_seconds = None
    _task_started_at = None

    def set_markdown_mode(self, mode):
        with self._lock:
            self.markdown_mode = mode
            self._changed()

    def _assistant_text(self, text):
        return self._safe(sanitize_inline_markup(self.redact(text)))

    def _command_status(self, manager, job_id):
        status = manager.display_status(job_id, preview=True)
        if 'preview' in status:
            text = status.pop('preview').replace('\r\n', '\n').replace('\r', '\n')
            lines = [line for line in self._safe(text).splitlines() if line.strip()]
            status.update(output='\n'.join(lines[-3:]), output_tail='')
        return status

    def refresh_jobs(self):
        """Refresh presentation only; tool observations remain immutable."""
        with self._lock:
            changed = False
            notices = []
            for record in self.events:
                if not isinstance(record, ToolRecord) or record.status_provider is None:
                    continue
                status = record.status_provider()
                if status and status != record.live_status:
                    record.live_status = status
                    changed = True
                if not status or status.get('complete'):
                    record.status_provider = None
                    if status.get('job_id') and not self._busy and record.name == 'run_command':
                        label = {'timed_out': '超时', 'cancelled': '已取消'}.get(
                            status.get('status'), '已完成' if status.get('ok') else '失败')
                        notices.append(TextRecord(f"后台任务 {status['job_id']} {label}\n", 'notice'))
            self.events.extend(notices)
            if changed:
                self._changed()

    def set_task_timer(self, base_seconds, *, running):
        with self._lock:
            self._task_base_seconds = max(0.0, float(base_seconds))
            self._task_started_at = monotonic() if running else None
            self._changed()

    def task_elapsed_seconds(self):
        if self._task_base_seconds is None:
            return None
        extra = (monotonic() - self._task_started_at) if self._task_started_at is not None else 0.0
        return max(0.0, self._task_base_seconds + extra)

    def _restore_timer(self, data):
        elapsed = (data.get("active_turn") or {}).get("elapsed_seconds")
        self._task_base_seconds = float(elapsed) if isinstance(elapsed, (int, float)) and elapsed > 0 else None
        self._task_started_at = None

    def _summary_record(self, text="", *, full=False):
        return SummaryRecord(text, full=full, expanded=self.thinking_display == "full")

    def _restore_user(self, message, row):
        if 'peer_id' in message:
            self.events.append(TextRecord(self._safe(restored(message['content'])) + "\n\n", 'notice'))
            return
        if 'runtime_notice' in message:
            self.events.append(TextRecord(f"· {self._safe(runtime_notice(message))}\n\n", 'notice'))
            return
        body = self._safe(message['content'])
        self.events.append(TextRecord('› ' + body + '\n\n', 'user', body_tokens=estimate_tokens(body), expanded=True))
        if row:
            totals = {k: row.get(k) if not row.get(k + "_missing") else None
                      for k in ("prompt", "completion", "cached", "reasoning")}
            self.events.append(TextRecord(f'  本轮合计 · {count_line(totals)}\n\n', 'usage'))

    def report_changes(self, summary):
        if summary:
            self._append(summary)
            if self.editor is None:
                self._write(summary.fragments(True))

    def _restore_calls(self, message, records, counts):
        for call in message.get('tool_calls', []):
            function = call['function']
            args = tool_arguments(function['arguments'])
            record = ToolRecord(function['name'], self.redact.value(args), group=self._group,
                                call_id=call['id'], round_number=(counts or {}).get('round'))
            record.link_poll(self._job_records)
            records[call['id']] = record
            self.events.append(record)

    def _restore_result(self, record, message):
        record.timing(message)
        content = message['content']
        try:
            result = json.loads(content)
        except ValueError:
            result = None
        self._store_tool_result(record, result if isinstance(result, dict) else {'output': content}, content)

    def table(self, rows):
        self._append(TableRecord([[self._safe(str(v)) for v in row] for row in rows]))


    @staticmethod
    def _body_count(record):
        label = '回复正文' if record.markdown else '用户正文'
        timing = '' if record.elapsed is None else f'{record.elapsed:.2f}s · '
        return 'class:tool.muted', f'  {timing}{label} ≈{record.body_tokens:,} tokens\n\n'

    def _message_fragments(self, record, width=100):
        enhanced = self.editor is not None
        live = record is self.stream_record
        if enhanced and record.long_input():
            if not (record.expanded or self.detailed):
                body = record.text.rstrip('\n')
                lines = body.splitlines()
                limit = max(40, width - 4)
                preview = [_clip(line, limit) for line in lines[:3]]
                yield 'class:user' if record.has_band() else '', '\n'.join(preview) + '\n\n'
                if len(lines) > 3:
                    yield 'class:fold', f'  ▸ {len(lines)-3} 行已折叠\n'
                else:
                    body_chars = len(body.removeprefix('› '))
                    yield 'class:fold', f'  ▸ 已折叠（共 {body_chars:,} 字符）\n'
            else:
                yield from record.render(enhanced=True, live=live, width=width, markdown_mode=self.markdown_mode)
                if not self.detailed:
                    if live:
                        yield '', '\n'
                    yield 'class:fold', '  ▴ 收起\n'
        elif enhanced and record.has_band() and not self.detailed:
            yield 'class:user', record.text[:-1] + f'  ≈{record.body_tokens:,} tokens\n'
            return
        else:
            yield from record.render(enhanced=enhanced, live=live, width=width, markdown_mode=self.markdown_mode)
        if live and self._stream_tools:
            yield '', '\n\n'
        yield from self._metadata(record, enhanced)

    def _metadata(self, record, enhanced):
        if record.interrupted and (enhanced or self.detailed):
            time = '' if record.elapsed is None else f'{record.elapsed:.2f}s · '
            tokens = '' if record.body_tokens is None else f'≈{record.body_tokens:,} tokens · '
            yield 'class:tool.muted', f'  {time}{tokens}已中断（已保留输出，未写入会话）\n'
            return
        if record.body_tokens is not None and (enhanced or self.detailed):
            if self.detailed:
                yield self._body_count(record)
            else:
                time = '' if record.elapsed is None else f'{record.elapsed:.2f}s · '
                yield 'class:tool.muted', f'  {time}≈{record.body_tokens:,} tokens\n'

    def _tool_fragments(self, event, detailed, width):
        if not detailed and (event.linked_poll or (event.poll_source and event.is_wait_only() and not event.result)):
            yield from poll_summary(event, width)
        else:
            yield from tool_fragments(event, detailed, width=width, interactive=self.editor is not None)
        if detailed and not self.detailed and event.name == 'run_command' and event.result:
            job = event.result.get('job_id')
            if job:
                for poll in self.events:
                    if isinstance(poll, ToolRecord) and poll.compact_hidden and poll.args.get('job_id') == job:
                        yield from tool_fragments(poll, True, width=width)
        yield '', '\n'

    def _event_parts(self, event, width):
        detailed = self.detailed or event.expanded
        if isinstance(event, TableRecord):
            yield from plain_table(event.rows, width)
            yield '', '\n'
        elif isinstance(event, CompactRecord):
            yield from event.fragments(detailed, width)
        elif isinstance(event, SummaryRecord):
            active = event is self.summary_record and event.elapsed is None
            yield from event.fragments(detailed, width=width, streaming=active)
        elif isinstance(event, ChangeSummary):
            yield from event.fragments(detailed)
        elif isinstance(event, ToolRecord):
            yield from self._tool_fragments(event, detailed, width)
        else:
            yield from self._message_fragments(event, width)

    def _records(self, start, width):
        last_group = None
        events = self.events[start:]
        for event in grouped(events) if self.editor is not None and not self.detailed else events:
            if isinstance(event, tuple):
                yield event
                continue
            if isinstance(event, ToolRecord):
                if event.compact_hidden and not self.detailed:
                    continue
                if event.name not in {'poll_command', 'cancel_command'}:
                    if last_group not in (None, event.group):
                        yield None, [('class:divider', '────────────\n')]
                    last_group = event.group
            elif isinstance(event, TextRecord) and event.style == 'user':
                last_group = None
            yield from self._record_parts(event, width)

    def _event_cache_key(self, event, width):
        secrets = len(self.redact.secrets) if hasattr(self.redact, 'secrets') else 0
        enhanced = self.editor is not None
        if isinstance(event, TextRecord):
            if event is getattr(self, 'stream_record', None):
                return None
            return ('text', width, self.detailed, event.expanded, enhanced, secrets,
                    len(event.text), event.elapsed, event.body_tokens, event.style, event.markdown,
                    event.interrupted, self.markdown_mode)
        if isinstance(event, ToolRecord):
            if event.streaming or event.status_provider is not None or event.result is None:
                return None
            detailed = self.detailed or event.expanded
            if detailed and not self.detailed and event.name == 'run_command':
                return None
            return ('tool', width, self.detailed, event.expanded, enhanced, secrets,
                    event.linked_poll, event.compact_hidden, event.elapsed, event.poll_tokens)
        if isinstance(event, SummaryRecord):
            if event is getattr(self, 'summary_record', None):
                return None
            return ('summary', width, self.detailed, event.expanded, enhanced, secrets,
                    len(event.text), event.elapsed, event.interrupted, event.full)
        if isinstance(event, (TableRecord, ChangeSummary)):
            return (type(event).__name__, width, self.detailed, event.expanded, enhanced, secrets)
        return None

    def _safe_parts(self, event, parts, width):
        cache = getattr(self, '_event_cache', None)
        if cache is None:
            cache = self._event_cache = {}
        key = self._event_cache_key(event, width)
        if key is None:
            return [(style, self._safe(text)) for style, text in parts]
        cached = cache.get(id(event))
        if cached is not None and cached[0] == key:
            return cached[1]
        safe = [(style, self._safe(text)) for style, text in parts]
        if len(cache) > max(256, len(self.events) * 2):
            cache.clear()
        cache[id(event)] = (key, safe)
        return safe

    def _record_parts(self, event, width):
        if isinstance(event, CompactRecord) and event.use_sections(self.detailed):
            yield from event.records(width, self.detailed)
            return
        cache = getattr(self, '_event_cache', None)
        key = self._event_cache_key(event, width)
        if cache is not None and key is not None:
            cached = cache.get(id(event))
            if cached is not None and cached[0] == key:
                yield event, cached[1]
                return
        parts = list(self._event_parts(event, width))
        if event.expanded and not self.detailed and not isinstance(event, TextRecord):
            if sum(text.count('\n') for _, text in parts) > 6:
                parts.append(('class:fold', '  ▴ 收起\n'))
        yield event, self._safe_parts(event, parts, width) if key is not None else parts

    def toggle_record(self, event):
        with self._lock:
            if self.detailed and not isinstance(event, CompactMessage):
                return
            if isinstance(event, (CompactSection, Fold)) or any(item is event for item in self.events):
                event.expanded = not event.expanded
                if isinstance(event, CompactRecord) and event.expanded:
                    for section in event.sections.values():
                        section.expanded = True
                self._changed()

    def fragments(self, start=0, *, width=100):
        with self._lock:
            if start == 0 and self._fragments_cache is not None and self._fragment_width == width:
                return self._fragments_cache
            result = []
            targets = {}
            for event, parts in self._records(start, width):
                if isinstance(event, (ToolRecord, Fold, ChangeSummary, SummaryRecord, CompactRecord, CompactSection)) or (
                        isinstance(event, TextRecord) and event.long_input()):
                    targets[len(result)] = (event, len(parts))
                if event is not None and self._event_cache_key(event, width) is not None:
                    result.extend(parts)
                else:
                    result.extend((style, self._safe(text)) for style, text in parts)
            if self._approval is not None:
                approval = []
                self._approval_fragments(approval)
                result.extend((style, self._safe(text)) for style, text in approval)
            if start == 0:
                self._fold_targets = targets
                self._fragment_width = width
                self._fragments_cache = result
            return result

    def toggle_details(self):
        with self._lock:
            self.detailed = not self.detailed
            self._changed()

    def search_record(self, notes, lead=None):
        message = notes if isinstance(notes, dict) else {"search_notes": notes, "search_lead": lead}
        records = search_records(message, self._safe, self._group)
        if not records:
            return
        with self._lock:
            position = self._search_position()
            self.events[position:position] = records
            self._changed()
        if self.editor is None:
            for item in records:
                self._write([*tool_fragments(item, self.detailed), ('', '\n')] if isinstance(item, ToolRecord)
                            else list(self._message_fragments(item)))

    def _search_position(self):
        """Place the card before this request's reply text and replace its progress notice."""
        start = getattr(self, '_request_start_index', 0)
        start = min(start, len(self.events))
        self.events[start:] = [event for event in self.events[start:] if not (
            isinstance(event, TextRecord) and event.style == 'notice' and SEARCH_PROGRESS in event.text)]
        return next((index for index in range(start, len(self.events))
                     if isinstance(self.events[index], TextRecord) and self.events[index].markdown),
                    len(self.events))

    def _approval_fragments(self, result):
        result.append(('class:tool.running', '\n需要确认的操作：\n'))
        for line in self._approval['details'].splitlines(keepends=True):
            style = 'diff.add' if line.startswith('+') else 'diff.remove' if line.startswith('-') else 'tool.command'
            result.append((f'class:{style}', line))
        result.append(('class:tool.running', '\n允许执行？ Y 批准 / N 拒绝\n'))
        if self._approval.get('rule') is not None:
            result.append(('class:tool.running', 'A 本会话记住此完整命令及工作目录\n'))
