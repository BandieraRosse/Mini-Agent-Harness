"""Apply live model and tool events to a terminal transcript under its existing lock."""
import json
from time import monotonic

from .budget import estimate_tokens, model_observation
from .inline_markup import AssistantStreamFilter
from .presentation import ToolRecord, poll_summary, preview_args, tool_arguments, tool_fragments
from .security import StreamRedactor
from .transcript import TextRecord, Transcript


class LiveTranscript(Transcript):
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

    def discard_attempt(self):
        """Remove only provisional rows, not tool results or concurrent notices."""
        with self._lock:
            self.discard_tool_stream()
            if self.editor is None and self.streaming:
                self._write([('', '\n〔上次输出中断，已丢弃〕\n')])
            self.reconcile_preview(None)
            if self.summary_record is not None:
                self.events[:] = [event for event in self.events if event is not self.summary_record]
            self.thinking = False
            self.begin_request()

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

    def _preview_args(self, name, record, safe_arguments):
        parsed = preview_args(name or (record.name if record else ''), safe_arguments)
        if isinstance(parsed.get('command'), str):
            # Decoding JSON escapes may reveal another partial secret prefix.
            parsed['command'] = StreamRedactor(self.redact).feed(parsed['command'])
        return self.redact.value(parsed)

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
            parsed = self._preview_args(name, record, safe_arguments)
            if record is None:
                record = ToolRecord(self._safe(name or '工具调用'), parsed)
                record.group = self._group
                record.streaming = True
                self._stream_tools[index] = record
                self.events.append(record)
            else:
                record.name = self._safe(name or record.name)
                record.args = parsed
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
        self.current_tool.compact_hidden = linked and self.current_tool.merge_only()
        if followup and self._processes is not None:
            self._track_job(job_id)
        self._changed()
        self._plain_tool(followup, linked)

    def _plain_tool(self, followup, linked):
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
        record.compact_hidden = record.merge_only()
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
            self._plain_result(record, original)

    def _plain_result(self, record, original):
        if not self.detailed and original and (record.compact_hidden or record.is_wait_only()):
            if not record.compact_hidden:
                self._write(list(poll_summary(record, 100)))
            if not record.result.get('complete'):
                return
            record = original
        self._write([*tool_fragments(record, detailed=self.detailed, interactive=False), ('', '\n')])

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
