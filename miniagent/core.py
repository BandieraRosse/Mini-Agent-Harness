"""The agent loop: checkpoint -> request -> checkpoint calls -> execute -> observe."""

import itertools
import json
import time
import uuid
from contextlib import closing

from . import goals, images, performance
from .activity import phase
from .composer import MediaPrompt, append_followups
from .live_action import before_request
from .edit_recovery import EditRecovery
from .change_tracker import ChangeTracker
from .compaction import apply_plan, Budgets, CompactPlan, check_view, excerpt, failure_details, failure_message
from .compaction import GuidanceTooLong, history_sizes, stale_read_ids, validated
from .compaction import compact_observation, checked_memory, repair_keep, selection_status, legacy_summary
from .compact_request import compact_request
from .compact_display import CompactRecord
from .user_history import UserHistory
from .api import APIError
from .transport import OutputLimitError
from .config import DEFAULT_OUTPUT_TOKENS
from .tools.dispatch import execute_calls as _dispatch_tool_calls, execute_tool_call, timed_execute, observation, track_job
from .reply import (ReplyGuard, continuation_prompt, discard_reply, failure_diagnostic,
                    request_work, review_goal, validate_reply)
from .budget import (AUTO_COMPACT_TOKENS, CONTEXT_TOKENS, PromptCalibration, context_usage_key,
                     estimate_tokens, model_history, request_size, tool_statistics, usage_counts)
from .prompts import active_messages, collect_turn_skills, fixed_messages, inject_sudo_notice
from .responses import sync_cache_key
from .tools.messaging import SessionChannel


INTERACTIVE_WAIT_MS = 30_000
RESUMABLE = {'interrupted', 'limit', 'waiting_jobs', 'awaiting_model', 'stalled'}


class Agent:
    def __init__(self, client, session, tools, fixed, ui, max_rounds=None, context_chars=None,
                 context_tokens=CONTEXT_TOKENS, *, phase_diagnostics=False):
        self.client, self.session, self.tools = client, session, tools
        self.fixed, self.ui = fixed, ui
        self.max_rounds, self.context_chars = max_rounds, context_chars
        self.calibration = PromptCalibration(session.data.get("context_measurement"))
        self.compaction_budgets = Budgets()
        self.context_tokens = context_tokens
        self.phase_diagnostics = phase_diagnostics
        self.vision = "auto"
        self._usage_cache = None
        self._sized_projection = None
        self.inbox = SessionChannel(session, ui, tools)
        if hasattr(ui, "inbox"):
            ui.inbox = self.inbox
        if hasattr(tools, "bind_session"):
            tools.bind_session(session)
        sync_cache_key(self.client, self.session)
        self._sync_vision()

    def _sync_vision(self):
        if hasattr(self.tools, "bind_vision"):
            self.tools.bind_vision(self.client.config, self.vision)

    @property
    def input_budget(self):
        if self.context_chars is not None:
            return self.context_chars
        return self.context_tokens - getattr(self.client.config, "max_tokens", DEFAULT_OUTPUT_TOKENS) - 4096

    def _size(self, value):
        return len(json.dumps(value, ensure_ascii=False)) if self.context_chars is not None else estimate_tokens(value)

    def context_usage(self):
        key = context_usage_key(self, images.budget(self.session, self.vision, self.client.config))
        if self._usage_cache is None or self._usage_cache[0] != key:
            self._usage_cache = (key, self._request_size(self.request_messages(fit=False), tokens=True))
        limit = self.compaction_threshold() if self.context_chars is None else self.context_tokens
        return self._usage_cache[1], limit

    def compaction_threshold(self):
        b = self.compaction_budgets
        reserve = b.index + b.instructions + b.output + b.margin
        compact_limit = max(self.input_budget // 2, self.context_tokens - reserve)
        return min(AUTO_COMPACT_TOKENS, self.input_budget, compact_limit)

    def tool_statistics(self):
        return tool_statistics(self.session.messages)

    def _request_size(self, messages, *, tokens=False, metrics=None):
        schemas = self.tools.schemas
        messages, media = images.preview(messages, self.session, self.client.config, self.vision)
        size = request_size(messages, schemas, self.client.config, chars=not tokens and self.context_chars is not None)
        if self.context_chars is not None:
            return size + media[0]
        estimate, calibrated = self.calibration.projection(size, messages, self.client.config, schemas, media=media)
        if metrics is not None:
            metrics['calibrated'] = int(calibrated)
        return estimate

    def _preview_count(self, until, start):
        return max(0, until - start) + bool(self.session.data["summary"])

    def request_messages(self, active=None, *, preview_count=None, fit=True, budget=None):
        if active is None:
            active = active_messages(self.session, self.tools)
            if preview_count is None:
                preview_count = self._preview_count(self.session.data["context_preview_until"], self.session.data["context_start"])
        preview_count = preview_count or 0
        fixed = fixed_messages(self.fixed, self.tools)
        fixed.extend(goals.context(self.session))
        messages = [*fixed, *model_history(active, preview_count)]
        budget = self.input_budget if budget is None else budget
        if not fit or self._request_size(messages) <= budget:
            return messages
        for limit in (16000, 8000, 4000, 2000, 1000, 512):
            bounded = [*fixed, *model_history(active, preview_count, limit)]
            if self._request_size(bounded) <= budget:
                return bounded
        return bounded

    def _save_context(self, **updates):
        if 'context_start' in updates:
            from .window_usage import checkpoint
            updates.update(checkpoint(self.session.data))
        previous = {key: self.session.data[key] for key in updates if key in self.session.data}
        self.session.data.update(updates)
        try:
            self.session.save()
        except BaseException:
            for key in updates.keys() - previous.keys():
                self.session.data.pop(key)
            self.session.data.update(previous)
            raise

    def compact(self, force=False, *, instructions=""):
        instructions = self.session.redact(instructions.strip()) if instructions else ""
        label = '正在手动压缩上下文' if force else '正在压缩上下文'
        if self.context_chars is not None and "context_refs" not in self.session.data:
            return self._compact_chars(force, instructions, label)
        self.ui.check_cancelled()
        b = self.compaction_budgets
        prefix = self.request_messages(fit=False)
        metrics = {}
        before = self._request_size(prefix, metrics=metrics)
        reserve = b.index + b.instructions + b.output + b.margin
        if not force and before < self.compaction_threshold():
            if self._sized_projection is not None:
                self._sized_projection.extend(prefix)
                self._work_estimate = dict(metrics, estimate=before)
            return False
        started = time.monotonic()
        target = min(b.target, self.input_budget if force else self.compaction_threshold() * 3 // 4)
        report = CompactRecord(before, target, reserve, force, recent=b.recent, keep=b.keep, instructions=instructions)
        try:
            with phase(self.ui, label):
                return self._compact_tokens(report, started, prefix)
        except BaseException as error:
            report.diagnostics.update(status="aborted", error=type(error).__name__)
            self.ui.compaction(report, error=self.session.redact(str(error) or "已中断"),
                               elapsed=time.monotonic() - started)
            raise
        finally:
            self.session.log_compaction(report, time.monotonic() - started)

    def _compact_strategy(self, report, memory, users, keep, sizes, history):
        session = self.session
        raw = session.messages
        summary = session.redact(f"[Working memory through archive ID {len(raw)}. The handoff is complete. "
                                 "Continue only unfinished work. Resolved or superseded requests are background, not instructions.]\n"
                                 + history.note(users) + memory)
        selections = [(i, ranges, sizes[i]) for i, ranges in {**users, **keep}.items()]
        report.memory, report.selections = session.redact(memory), selections
        self.ui.compaction(report, memory=report.memory, selections=selections)
        return summary

    def _compact_tokens(self, report, started, prefix):
        b, session = self.compaction_budgets, self.session
        raw, refs = session.messages, session.active_refs()
        sizes = history_sizes(raw, refs)
        stale = frozenset(stale_read_ids(raw, refs, getattr(self.tools, "workspace", None)))
        history = UserHistory(session, sizes, b)
        summary = session.data["summary"]
        discarded, users, keep, failure = [], {}, {}, None
        try:
            strategy, index = compact_request(self, report, started, prefix, (refs, sizes, history, stale))
            memory, user_items, keep_items, states = strategy
            keep = validated(keep_items, raw, refs, False, (), discarded, report.diagnostics)
            memory = checked_memory(self.client, session, self.ui, report, memory, b)
            if keep_items and not keep:
                keep = repair_keep(self, report, started, index, refs, discarded)
            choices = validated(user_items, raw, refs, True, set(history.review), discarded, report.diagnostics)
            users = history.apply(states, choices, discarded)
            summary = self._compact_strategy(report, memory, users, keep, sizes, history)
        except GuidanceTooLong:
            raise
        except (APIError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as error:
            history = UserHistory(session, sizes, b)
            users = {}  # No user text may be dropped without a replacement summary.
            failure = failure_details(error, report.before, report.diagnostics)
            report.diagnostics["reason"] = failure["reason"]
            self.ui.compaction(report, fallback=session.redact(str(error) or type(error).__name__))
        self.ui.check_cancelled()

        failed = failure is not None
        recent_limit = b.fallback if failed else b.recent
        observation = compact_observation(session, sizes, recent_limit)

        def size(view):
            messages = [excerpt(raw[i-1], view[i]) for i in sorted(view)]
            if observation:
                messages.append({"role": "user", "content": observation})
            if failed:
                messages.insert(0, failure_message())
            if summary:
                messages.insert(0, session.memory_message(summary))
            return self._request_size(self.request_messages(messages, fit=False))

        view, sources = apply_plan(raw, refs, CompactPlan(keep, users, failed, b, stale),
                                   lambda v: size(v) <= report.target, discarded)
        status = selection_status(report.diagnostics, keep, view, failed)
        after = size(view)
        if after > min(b.emergency, self.input_budget):
            raise ValueError(f"受保护上下文 {after} tokens 超过可用预算；已暂停并保留旧上下文")
        check_view(raw, list(view.items()), len(raw))
        retained_sizes = history_sizes(raw, view)
        checkpoint = history.checkpoint(retained_sizes, report.diagnostics, failed)
        report.diagnostics.update(status=status, after=after, archived=len(refs)-len(view),
                                  compact_round=checkpoint.get("compact_round", session.data.get("compact_round", 0)))
        report.diagnostics["user_excerpted"] = sum(bool(view.get(i)) for i in history.sizes)
        result = dict(after=after, sources=sources, states=history.states, recent=recent_limit, retained_ranges=view,
                      retained=sum(retained_sizes.values()), saved=report.diagnostics["user_tokens_saved"],
                      archived=len(refs)-len(view), discarded=[session.redact(item) for item in discarded],
                      emergency=after > b.regular, elapsed=time.monotonic()-started)
        checkpoint["compact_reports"] = report.checkpoint(session.data, refs, result)
        self._save_context(**checkpoint, context_refs=list(view.items()), context_tool_lines=True, context_failure=failed,
                           compaction_failure=failure, context_observation=observation, summary=summary,
                           context_start=len(raw), context_preview_until=len(raw))
        self.ui.compaction(report, **result)
        return True

    def _compact_chars(self, force, instructions, label):
        self.ui.check_cancelled()
        size = self._request_size(self.request_messages(fit=False))
        if not force and size <= self.input_budget:
            return False
        start = self.session.data["context_start"]
        history = self.session.messages
        cut = max(start, len(history) - 6)
        while cut > start and history[cut]["role"] == "tool":
            cut -= 1
        old_until = self.session.data["context_preview_until"]
        if not force:
            # Change the cached prefix only under pressure, and keep this
            # projection on later requests and after session restore.
            until = max(old_until, cut)
            candidate = self._preview_count(until, start)
            active = self.session.active_messages()
            fitted_size = self._request_size(self.request_messages(active, preview_count=candidate))
            if fitted_size <= self.input_budget:
                if until > old_until and self._request_size(
                        self.request_messages(active, preview_count=candidate, fit=False)) < size:
                    self._save_context(context_preview_until=until)
                return False
            size = fitted_size
        if cut <= start:
            if size > self.input_budget and self._request_size(self.request_messages()) > self.input_budget:
                raise ValueError("Current input exceeds the context budget even after result paging. Shorten input or increase --context-tokens.")
            return False
        self.ui.notice("正在压缩较早上下文；完整记录保留在会话中。")
        with phase(self.ui, label):
            summary = legacy_summary(self, start, cut, instructions, force)
        retained = [self.session.memory_message(summary), *history[cut:]]
        until = max(cut, old_until)
        if self._request_size(self.request_messages(retained, preview_count=1 + until - cut)) > self.input_budget:
            raise ValueError("Recent input still exceeds context budget; original history preserved.")
        self._save_context(summary=summary, context_start=cut, context_preview_until=until)
        return True

    def _execute(self, call):
        return execute_tool_call(self.tools, call)

    def execute_calls(self, calls):
        return _dispatch_tool_calls(self.tools, calls)

    @property
    def can_continue(self):
        data = self.session.data
        return bool(self.session.messages and data['status'] in RESUMABLE or self._paused_jobs())

    def _paused_jobs(self):
        return [turn for turn in self.session.data.get('paused_turns', []) if turn.get('jobs')]

    def continuation_start(self):
        data = self.session.data
        if data["status"] in RESUMABLE:
            return (data.get("active_turn") or {}).get("start")
        return paused[-1]["start"] if (paused := self._paused_jobs()) else None

    def _select_turn(self, prompt):
        data = self.session.data
        paused = self._paused_jobs()
        prior = data.get('active_turn')
        if prior is None and data['status'] in RESUMABLE:
            prior = self.session.legacy_turn()
        if prompt is not None:
            if prior and prior.get('jobs') and data['status'] in RESUMABLE:
                paused = [*paused, {**prior, 'status': data['status']}]
            # Adopt processes started before the first turn (embedding API).
            jobs = [job['job_id'] for job in self.tools.completion_blockers()] if (
                prior is None and not paused and hasattr(self.tools, 'completion_blockers')) else []
            data.update(active_turn={'jobs': jobs, 'start': len(self.session.messages),
                                     'rounds': 0, 'elapsed_seconds': 0.0},
                        paused_turns=paused, status='running')
            if paused:
                self.session.append({'role': 'user', 'content': 'MiniAgent runtime: Earlier work remains paused. '
                                     'Address the new input as its own request.'})
        elif data['status'] not in RESUMABLE and paused:
            turn = paused[-1]
            data.update(active_turn={k: v for k, v in turn.items() if k != 'status'},
                        paused_turns=paused[:-1], status=turn['status'])
        else:
            data['active_turn'] = prior or {'jobs': [], 'start': 0}
        data['active_turn'].setdefault('rounds', 0)
        data['active_turn'].setdefault('elapsed_seconds', 0.0)

    def _completion_blockers(self):
        manager = getattr(self.tools, 'process_manager', None)
        blockers = []
        for job_id in self.session.data.get('active_turn', {}).get('jobs', []):
            status = manager.display_status(job_id) if manager is not None else {}
            blockers.append({'job_id': job_id, 'status': ('unobserved' if status.get('complete') else 'running')
                             if status else 'unknown',
                             'next_action': 'Call poll_command with this job_id to observe the outcome.'})
        return blockers

    def _has_followup(self):
        # Enter reserves the next request; only consumption waits for withdrawal.
        return self.ui.has_pending_inputs() or self.inbox.waiting()

    def _wait_for_jobs(self, jobs):
        with phase(self.ui, '正在等待后台任务'):
            return self._wait_jobs(jobs)

    def _wait_jobs(self, jobs):
        manager = self.tools.process_manager
        ready = []
        for job in jobs:
            job_id = job['job_id']
            if job['status'] == 'running':
                if manager.turn_wait_ms is not None and not self._wait_notice:
                    started = time.monotonic()
                    with performance.elapsed(self.session, 'background_wait_ms'):
                        done = manager.wait_for_job(job_id, manager.turn_wait_ms)
                    manager.turn_wait_ms = max(0, manager.turn_wait_ms - (time.monotonic() - started) * 1000)
                    if not done and not self._has_followup():
                        self._wait_notice = True
                        self.ui.notice('后台任务仍在等待；退出后会自动继续。增强终端按 Esc 暂停等待，空输入时按 Ctrl+C 打开任务菜单。')
                with performance.elapsed(self.session, 'background_wait_ms'):
                    completed = manager.wait_for_job(job_id)
                if not completed:
                    if self._has_followup():
                        break
                    raise ValueError('后台任务未能在清理时限内退出；可用 /continue 再检查。')
            ready.append(job)
        if ready:
            self._poll_jobs(ready)
        return len(ready) == len(jobs)

    def _poll_jobs(self, jobs):
        if not jobs:
            return
        calls = [{"id": "runtime_" + uuid.uuid4().hex, "type": "function", "function": {
            "name": "poll_command", "arguments": json.dumps({"job_id": job['job_id']})}}
            for job in jobs]
        self.session.append({"role": "assistant", "content": None, "tool_calls": calls})
        self._run_calls(calls)

    def _run_calls(self, calls):
        with performance.elapsed(self.session, 'tool_wall_ms'), closing(self.execute_calls(calls)) as dispatch:
            self._observe_calls(dispatch)

    def run(self, prompt=None, *, interactive=None, attachments=()):
        if prompt is None and not self.can_continue:
            raise ValueError("当前会话没有可继续的任务。")
        refs = None
        if attachments:
            if not prompt:
                raise ValueError("附件需要配合新任务发送。")
            images.require_media(self.client.config, self.vision, attachments)
            refs = images.snapshot(self.session, self.client.config, attachments)
        self._turn_base_elapsed = 0.0
        self._turn_started = time.monotonic()
        self._prior_work_ms = self.session.data['usage'].get('work_ms', 0)
        manager = self.tools.process_manager if interactive is not None else None
        if manager is not None:
            manager.turn_wait_ms = INTERACTIVE_WAIT_MS if interactive else None
            manager.followup_pending = self._has_followup if interactive or self.ui.editor else self.inbox.waiting
        try:
            return self._run(prompt, managed_wait=manager is not None, refs=refs)
        finally:
            self.inbox.finish()
            if manager is not None:
                manager.turn_wait_ms = None
                manager.followup_pending = None
                manager.followup_interrupted_wait = False
            total_elapsed = self._flush_turn_elapsed()
            if hasattr(self.ui, "set_task_timer"):
                self.ui.set_task_timer(total_elapsed, running=False)
            if isinstance(getattr(self.tools, 'changes', None), ChangeTracker):
                self.ui.report_changes(self.tools.change_summary())
            self.ui.work_summary(total_elapsed)

    def _flush_turn_elapsed(self):
        total = round(self._turn_base_elapsed + max(0.0, time.monotonic() - self._turn_started), 3)
        if isinstance(turn := self.session.data.get("active_turn"), dict):
            turn["elapsed_seconds"] = total
            self.session.data['usage']['work_ms'] = self._prior_work_ms + round((total - self._turn_base_elapsed) * 1000)
        return total

    def _has_more_rounds(self, number):
        return self.max_rounds is None or number < self.max_rounds

    def _round_range(self):
        return itertools.count(1) if self.max_rounds is None else range(1, self.max_rounds + 1)

    def _record_reply(self, message, response, display, number):
        turn = self.session.data["active_turn"]
        round_no = int(turn.get("rounds") or 0) + 1
        turn["rounds"] = self.ui.current_round = round_no
        self.session.append(message, counts={**usage_counts(response.get("usage")), "round": round_no})
        deferred = bool(message.get("completion_deferred"))
        display.reconcile(message, admitted=not deferred)
        if message.get("tool_calls"):
            return
        self.ui.usage(response.get("usage") or {})
        if self.phase_diagnostics and message.get("phase") is None:
            diagnostic = {**response.get("phase_diagnostic", {}), "round": number,
                          "stage": "reply", "phase": "missing", "deferred": deferred}
            self.ui.notice("阶段诊断：" + json.dumps(diagnostic, sort_keys=True))

    def _append_user(self, prompt, refs=None):
        if isinstance(prompt, MediaPrompt):
            images.require_media(self.client.config, self.vision, prompt.attachments)
            refs = images.snapshot(self.session, self.client.config, prompt.attachments, followup=True)
            prompt = str(prompt)
        if refs:
            index = len(self.session.messages) + 1
            prompt += f"\n[附件 #{index} · {len(refs['hashes'])} 个]"
        self.ui.user(prompt)
        requested = collect_turn_skills(self.tools, self.session, prompt)
        extra = {**({"images": refs} if refs else {}), **({"requested_skills": requested} if requested else {})}
        self.session.append({"role": "user", "content": prompt, **extra})

    def _append_pending_inputs(self):
        jobs = self.session.data.get('active_turn', {}).get('jobs')
        followup = append_followups(self.ui, self._append_user, jobs, getattr(self.tools, 'process_manager', None))
        received = self.inbox.drain() or followup
        if received and (goal := goals.active(self.session)):
            goal["evidence"] = ""
        return received

    def _prepare_request(self, managed_wait, wait_before_request, resuming):
        self.ui.check_cancelled()
        followup = self._append_pending_inputs()
        pending_jobs = self._completion_blockers()
        if managed_wait and not followup and pending_jobs and (
                wait_before_request or self.tools.process_manager.turn_wait_ms == 0):
            while not self._wait_for_jobs(pending_jobs):
                if self._append_pending_inputs():
                    followup = True
                    break
                pending_jobs = self._completion_blockers()
            pending_jobs = self._completion_blockers()
        elif resuming and not managed_wait:
            self._poll_jobs([job for job in pending_jobs if job['status'] == 'unknown'])
            pending_jobs = self._completion_blockers()
        return pending_jobs, followup

    def _prepare_context(self, followup):
        self._prepare_started = time.monotonic()
        if before_request(self.ui) and self._append_pending_inputs():
            followup = True
        self._sync_vision()
        if images.reserve(self.session, self.vision, self.client.config) >= self.input_budget:
            raise ValueError("请减少附件数量或增加上下文窗口。")
        # Preserve compact() overrides used by experiment harnesses. A projection
        # is reusable only for this call, and only when no compaction occurred.
        self._sized_projection = []
        self._work_estimate = None
        try:
            compacted = self.compact()
            prefix = self._sized_projection
        finally:
            self._sized_projection = None
        # Compression can take minutes. Drain again before building the request,
        # never while the compactor is indexing the original history.
        if compacted:
            self._prepare_started = time.monotonic()
            before_request(self.ui)
            if self._append_pending_inputs():
                followup = True
        return followup, prefix if prefix and not compacted else self.request_messages()

    def _work_request(self, messages, window=None):
        self.inbox.inject(messages, lambda batch: self._request_size(batch) <= self.input_budget)
        inject_sudo_notice(messages, self.tools, lambda batch: self._request_size(batch) <= self.input_budget)
        if images.active_id(self.session) is not None and self._request_size(messages) > self.input_budget:
            raise ValueError("附件超过当前任务预算，请减少附件数量或增加上下文窗口。")
        window = window or images.window(self.session, self.vision, self.client.config, messages)
        request = images.attach(messages, self.session, self.client.config, self.vision, batches=window.users)
        return window.attach(request, self.session, self.client.config)

    def _send_work(self, messages, schemas, callbacks):
        count = len(messages)
        window = images.window(self.session, self.vision, self.client.config, messages)
        request = self._work_request(messages, window)
        media = window.budget()
        metrics = self._work_estimate if len(messages) == count else None
        if not metrics or self.context_chars is not None:
            metrics = {}
            metrics['estimate'] = self._request_size(messages, tokens=True, metrics=metrics)
        matched = images.matches_budget(messages, request, media)
        metrics.update(prepare_ms=performance.ms(self._prepare_started), media_tokens=media[0], media_match=int(matched))
        response = performance.complete(self.session, self.client, 'work', request, schemas, metrics=metrics, **callbacks)
        return response, matched, media[1], window

    def _request_reply(self, pending_jobs, number, followup, guard):
        goal = goals.active(self.session)
        display, messages, schemas, result = request_work(self, followup, guard, pending_jobs or goal)
        response, matched, media_key, window = result
        self.session.record_usage(response.get("usage"))
        self.ui.check_cancelled()
        message, calls, final, ids = validate_reply(response["choices"][0], self.session.messages)
        window.record_media(message)
        self.session.data.pop("last_failure", None)
        display.finish_summary(message, ids)
        blockers = self._completion_blockers() if not calls else []
        self.session.data["status"] = "running"
        reply = next(model_history([message]))
        if matched:
            self.calibration.observe(window.project(messages), schemas, self.client.config, response.get("usage"), reply, media_key=media_key)
            self.session.data["context_measurement"] = self.calibration.measurement
        decision = None
        if final and (blockers or goal):
            message["completion_deferred"] = True
        try:
            if final and goal and not blockers:
                decision = review_goal(self, goal, messages, reply)
                final = bool(decision)
                if final:
                    message.pop("completion_deferred")
        finally:
            self._record_reply(message, response, display, number)
        return message, calls, final, blockers, response.get("usage") or {}, decision

    def _finish_or_continue(self, message, final, blockers, decision, number):
        """Return True/False for a terminal state, None for another request."""
        if final and not blockers:
            if self._has_more_rounds(number) and self._append_pending_inputs():
                return None
            self._flush_turn_elapsed()
            if decision:
                self.session.data["goal"]["status"] = decision
            self.session.data["status"] = "complete"
            self.session.save()
            return True
        if final:
            self.ui.notice("必需任务尚未完成或结果未被观察，继续检查后再收尾。")
            continuation = "Final answer deferred. Required job results must be observed: " + json.dumps(blockers)
        else:
            continuation = continuation_prompt(self, message)
        self.session.append({"role": "user", "content": "MiniAgent runtime: " + continuation})
        return None

    def _prompt_short_reply(self):
        self.session.append({"role": "user", "content": "MiniAgent runtime: Output limit reached. "
                             "The incomplete reply was discarded and no calls from it ran. "
                             "Use less reasoning and answer concisely. Reuse existing tool results. "
                             "Split large edits into smaller calls and keep each reply short."})

    def _repair_interruption(self, error, stage, prompt):
        self._flush_turn_elapsed()
        discard_reply(self.ui, self.client.config, stage == "model_request")
        if stage == 'model_request':
            self.ui.notice('模型请求已中断。')
        if isinstance(error, OutputLimitError):
            self.ui.notice("已达到输出上限。可用 /continue 分段继续，或调整 --max-output-tokens。")
            self._prompt_short_reply()
        awaiting = self.session.data['status'] == 'awaiting_model'
        if isinstance(error, KeyboardInterrupt):
            self.session.data.pop("last_failure", None)
        if isinstance(error, (APIError, OSError, ValueError)) and (
                stage == "model_request" or prompt is None or awaiting or isinstance(error, OutputLimitError)):
            diagnostic = failure_diagnostic(self.session, error, stage)
            self.session.data['last_failure'] = diagnostic
            self.ui.notice('请求诊断：' + json.dumps(diagnostic, ensure_ascii=False))
        self.session.repair('awaiting_model' if awaiting else 'interrupted')

    def _dispatch_calls(self, calls, usage):
        try:
            self._run_calls(calls)
        finally:
            self.ui.usage(usage)
        self.ui.check_cancelled()

    def _begin_turn(self, prompt, refs):
        self.ui.check_cancelled()
        if hasattr(self.tools, "bind_session"):
            self.tools.bind_session(self.session)
        sync_cache_key(self.client, self.session)
        self._sync_vision()
        self._wait_notice = False
        if sync := getattr(self.tools, "sync_skill_catalog", None):
            sync()
        self._select_turn(prompt)
        turn = self.session.data["active_turn"]
        key = (id(self.session), turn.get("start"))
        if prompt is not None or getattr(self, "_edit_turn", None) != key:
            self._edit_turn = key
            self._edit_recovery = EditRecovery()
            if hasattr(self.tools, "changes"):
                self.tools.changes = ChangeTracker()
        self._turn_base_elapsed = float(turn.get("elapsed_seconds") or 0.0)
        self._turn_started = time.monotonic()
        if hasattr(self.ui, "set_task_timer"):
            self.ui.set_task_timer(self._turn_base_elapsed, running=True)
        event = getattr(self.ui, '_cancel_event', None)
        if hasattr(event, 'job_ids'):
            event.job_ids = set(self.session.data['active_turn']['jobs'])
        if self.session.data['status'] != 'awaiting_model':
            self.session.data['status'] = 'running'
        if prompt is not None:
            self._append_user(prompt, refs)

    def _run(self, prompt, *, managed_wait=False, refs=None):
        self._begin_turn(prompt, refs)
        self.inbox.start()
        guard = ReplyGuard()
        stage, retried_output, wait_before_request = 'waiting_jobs', False, prompt is None
        try:
            for number in self._round_range():
                stage = "waiting_jobs"
                pending, followup = self._prepare_request(managed_wait, wait_before_request, prompt is None)
                stage = "model_request"
                try:
                    message, calls, final, blockers, usage, decision = self._request_reply(pending, number, followup, guard)
                except OutputLimitError:
                    if retried_output or not self._has_more_rounds(number):
                        raise
                    retried_output = True
                    discard_reply(self.ui, self.client.config, True)
                    self._prompt_short_reply()
                    self.ui.notice("已达到输出上限，已丢弃未完成的回复。自动重试一次，请模型精简并分段处理。")
                    continue
                wait_before_request = managed_wait and final and bool(blockers)
                if calls:
                    stage = "tool_execution"
                    self._dispatch_calls(calls, usage)
                if guard.stalled(message, final):
                    if self._has_more_rounds(number) and self._append_pending_inputs():
                        guard.reset()
                        continue
                    self._flush_turn_elapsed()
                    self.session.data["status"] = "stalled"
                    self.session.save()
                    self.ui.notice("连续多轮只有中间说明或计划，已暂停。可用 /continue 继续。")
                    return False
                if calls:
                    continue
                outcome = self._finish_or_continue(message, final, blockers, decision, number)
                if outcome is not None:
                    return outcome
            stage = "waiting_jobs"
            return self._round_limit(managed_wait)
        except BaseException as error:
            self._repair_interruption(error, stage, prompt)
            raise

    def _round_limit(self, managed_wait):
        if managed_wait and (jobs := self._completion_blockers()):
            self._wait_for_jobs(jobs)
        self._flush_turn_elapsed()
        if self.session.data['status'] != 'awaiting_model':
            self.session.data["status"] = "limit"
        self.session.save()
        self.ui.notice(f"已达到 {self.max_rounds} 轮上限。可用 /continue 继续；未自动重放任何操作。")
        return False

    def _observe_calls(self, dispatch):
        for call, future in dispatch:
            self.ui.check_cancelled()
            function = call.get("function", {})
            name = function.get("name", "unknown")
            self.ui.tool(name, function.get("arguments", ""), call_id=call["id"])
            result, elapsed, started = future.result() if future is not None else timed_execute(self.tools, call)
            track_job(self.session.data, name, result)
            self._edit_recovery.observe(name, result)
            entry = observation(call["id"], result, elapsed, started - self._turn_started, future is not None)
            self.session.append(entry)
            self.ui.result(result, elapsed=elapsed, timing=entry)
