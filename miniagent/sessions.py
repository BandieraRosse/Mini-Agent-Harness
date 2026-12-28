"""Append-only observations with atomic checkpoints and no execution replay."""

import json
import os
import re
import tempfile
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from .config import write_private
from .images import validate_refs, validate_tool_audio, validate_tool_image
from .budget import add_usage, usage_counts
from .locks import LockBusyError, acquire_lock
from .lifecycle import log_event
from .security import Redactor
from . import __version__, goals
from .processes import shell_description
from .shell_info import shell_info
from .session_journal import JOURNAL_FIELDS, journal_path, read_checkpoint, read_journal, signature
from .storage import checked, workspace_root
from .tables import get_cwidth
from .tool_errors import tool_failure


COMPACT_LOG = Path("logs/compact.log")


def _conversation_text(messages):
    return "\n".join(
        m["content"] for m in messages if isinstance(m, dict)
        and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
    ).casefold()


def truncate_title(text, max_cells=24):
    text = " ".join(text.split())
    if get_cwidth(text) <= max_cells:
        return text
    width = 0
    cut = 0
    for idx, char in enumerate(text):
        cell = get_cwidth(char)
        if width + cell > max_cells - 1:
            break
        width += cell
        cut = idx + 1
    piece = text[:cut].rstrip()
    space = piece.rfind(" ")
    if space >= cut // 2 and text[cut:cut + 1] not in ("", " "):
        piece = piece[:space].rstrip()
    return (piece or text[:1]) + "…"


def _short_title(text):
    return truncate_title(text[:2000], max_cells=24)


def _compact_lines(line, previous):
    remaining = 512 * 1024
    for row in [line, *previous[:199]]:
        remaining -= len(row.encode("utf-8")) + 1
        if remaining < 0:
            break
        yield row


def safe_compact_log(workspace, path):
    if path != workspace_root(workspace) / COMPACT_LOG or path.resolve() != path:
        return False
    if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
        return False
    return not path.exists() or (path.is_file() and path.stat().st_nlink == 1)


def now():
    return datetime.now(timezone.utc).isoformat()


def _activity_time(row):
    try:
        return datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return float("-inf")


def _validate_message_usage(rows, messages):
    if not isinstance(rows, dict):
        raise ValueError("Invalid message usage")
    required = {"prompt", "completion", "cached", "reasoning"}
    allowed = required | {"round"}
    for key, row in rows.items():
        if (not re.fullmatch(r"0|[1-9][0-9]{0,8}", key) or int(key) >= len(messages)
                or messages[int(key)]["role"] != "assistant" or not isinstance(row, dict)
                or not (required <= set(row) <= allowed)
                or any(v is not None and (type(v) is not int or v < 0) for v in row.values())):
            raise ValueError("Invalid message usage entry")


def _validate_message(message):
    if (not isinstance(message, dict) or not isinstance(message.get("role"), str)
            or message["role"] not in {"user", "assistant", "tool"}):
        raise ValueError("Invalid session message")
    if message["role"] == "tool":
        raise ValueError("Orphan tool result in session")
    if message.get("content") is not None and not isinstance(message["content"], str):
        raise ValueError("Invalid message content")
    if message["role"] == "user" and not isinstance(message.get("content"), str):
        raise ValueError("User messages must contain text")
    _validate_display(message)
    _validate_reasoning(message)
    _validate_phase(message)


def _legacy_reasoning(message):
    return message.get("responses_items") and message.get("reasoning_content") and "reasoning_source" not in message


def _validate_display(message):
    if "native_search" in message:
        from .native_search import validate
        validate(message["native_search"])
    if "search_notes" in message and (not isinstance(message["search_notes"], list)
                                      or not all(isinstance(note, str) for note in message["search_notes"])):
        raise ValueError("Invalid stored search details")
    if "search_lead" in message and not isinstance(message["search_lead"], str):
        raise ValueError("Invalid stored search lead")
    if "reasoning_source" in message and not isinstance(message["reasoning_source"], str):
        raise ValueError("Invalid reasoning source")


def _validate_reasoning(message):
    if "reasoning_summary" in message and not isinstance(message["reasoning_summary"], str):
        raise ValueError("Invalid stored public summary")
    if "deepseek_thinking" in message and type(message["deepseek_thinking"]) is not bool:
        raise ValueError("Invalid thinking display flag")
    for key in ("summary_seconds", "reply_seconds"):
        if key in message and (type(message[key]) not in (int, float) or not 0 <= message[key] < float("inf")):
            raise ValueError("Invalid stored message duration")
    if message.get("reasoning_content") is not None and not isinstance(message["reasoning_content"], str):
        raise ValueError("Invalid stored reasoning content")


def _validate_phase(message):
    if message.get("phase") is not None and (message["role"] != "assistant" or message["phase"] not in ("commentary", "final_answer")):
        raise ValueError("Invalid stored assistant phase")
    if 'completion_deferred' in message and (message['role'] != 'assistant' or type(message['completion_deferred']) is not bool):
        raise ValueError('Invalid stored completion state')
    if 'phase_missing' in message and (message['role'] != 'assistant' or type(message['phase_missing']) is not bool):
        raise ValueError('Invalid stored phase repair state')
    if 'phase_confirmation' in message and (message['role'] != 'assistant' or type(message['phase_confirmation']) is not bool):
        raise ValueError('Invalid stored phase confirmation')


def _call_ids(message, seen):
    calls = message.get("tool_calls") or []
    if not isinstance(calls, list):
        raise ValueError("Stored tool calls must be an array")
    if calls and message["role"] != "assistant":
        raise ValueError("Only assistants can call tools")
    ids = []
    for call in calls:
        if (not isinstance(call, dict) or not isinstance(call.get("id"), str)
                or call.get("type") != "function" or not isinstance(call.get("function"), dict)
                or not isinstance(call["function"].get("name"), str) or not call["function"]["name"]
                or not isinstance(call["function"].get("arguments"), str)):
            raise ValueError("Invalid stored tool call")
        call_id = call["id"]
        if not call_id or call_id in seen:
            raise ValueError("Duplicate stored tool call ID")
        seen.add(call_id)
        ids.append(call_id)
    return ids


def validate_and_repair(messages, *, live=False):
    if not isinstance(messages, list):
        raise ValueError("Session messages must be an array")
    result, index, seen = [], 0, set()
    while index < len(messages):
        message = messages[index]
        _validate_message(message)
        result.append(message)
        index += 1
        ids = _call_ids(message, seen)
        outputs = {}
        while index < len(messages) and isinstance(messages[index], dict) and messages[index].get("role") == "tool":
            output = messages[index]
            call_id = output.get("tool_call_id")
            if call_id not in ids or call_id in outputs or not isinstance(output.get("content"), str):
                raise ValueError("Invalid tool result pairing")
            outputs[call_id] = output
            index += 1
        for call_id in ids:
            if live and call_id not in outputs and index == len(messages):
                continue
            result.append(outputs.get(call_id, {
                "role": "tool", "tool_call_id": call_id,
                "content": json.dumps(tool_failure("OUTCOME_UNKNOWN",
                    "Execution outcome unknown after interruption. Inspect current state; do not replay automatically.", interrupted=True)),
            }))
    return result


class Session:
    def __init__(self, workspace, provider, model, *, save=True, redact=None):
        self.workspace = Path(workspace).resolve()
        self.enabled = save
        self.image_memory = {}
        self.redact = redact or Redactor()
        self._pending_appends = 0
        self._writer = None
        self.shared = False
        self.follow_busy = False
        self._closed = False
        self.viewer = False
        self.on_message = None
        self._new_epoch = True
        self.dirty = False
        self.data = {
            "version": 1, "id": datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8],
            "workspace": str(self.workspace), "provider": provider, "model": model,
            "usage": {}, "created_at": now(), "updated_at": now(), "messages": [],
            "summary": "", "context_start": 0, "context_preview_until": 0, "status": "idle",
        }

    @property
    def messages(self):
        return self.data["messages"]

    @property
    def directory(self):
        return checked(workspace_root(self.workspace) / "sessions")

    @property
    def path(self):
        return self.directory / (self.data["id"] + ".json")

    def close(self):
        self._closed = True
        self._unlock()

    def _unlock(self):
        if self._writer is not None:
            self._writer.close()
            self._writer = None

    def share(self):
        self.flush()
        stamp = signature(self.path)
        self.shared = True
        self._unlock()
        return stamp

    def reclaim(self, stamp):
        """Reuse the in-memory snapshot only if still current under the lock."""
        try:
            writer = acquire_lock(self.workspace, f"session-{self.data['id']}.lock")
        except LockBusyError:
            return False
        try:
            if signature(self.path) != stamp:
                return False
            self._writer, self.shared = writer, False
            return True
        finally:
            if self._writer is not writer:
                writer.close()

    def _acquire_writer(self, identifier):
        try:
            return acquire_lock(self.workspace, f"session-{identifier}.lock")
        except LockBusyError as exc:
            raise ValueError(f"会话 {identifier} 已在使用中。请等待当前任务结束，或用 /takeover 停止后台任务并接管。") from exc

    def require_control(self):
        if self.viewer:
            raise ValueError("只读查看中，使用 /takeover 获取控制权。")

    def _ensure_writer(self):
        self.require_control()
        if self.shared:
            raise ValueError("会话尚未同步，请重新提交。")
        if self._closed:
            raise ValueError("Session is closed")
        if self.enabled and self._writer is None:
            self._writer = self._acquire_writer(self.data["id"])

    def flush(self):
        if not self.viewer and (self.dirty or self._pending_appends):
            self.save()

    def save(self, *, preserve_time=False):
        if not self.enabled or self.viewer:
            return
        if not self.messages:
            checked(workspace_root(self.workspace))
            return
        self._ensure_writer()
        self.dirty = True
        self.data.setdefault("last_message_at", self.data.get("updated_at", now()))
        if not preserve_time:
            self.data["updated_at"] = now()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        journal = journal_path(self.path)
        text = json.dumps(self.redact.value(self.data), ensure_ascii=False, indent=2) + "\n"
        fd, name = tempfile.mkstemp(prefix=".checkpoint-", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            # Sequence numbers make leftover records harmless if this cleanup
            # fails or the process dies between checkpoint and journal removal.
            try:
                journal.unlink(missing_ok=True)
            except OSError:
                pass
            self._pending_appends = 0
            self.dirty = False
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def log_compaction(self, report, elapsed):
        """Keep recent diagnostics separate from conversations and journals."""
        if not self.enabled:
            return
        try:
            path = workspace_root(self.workspace) / COMPACT_LOG
            with acquire_lock(self.workspace, "compact-log.lock"):
                if not safe_compact_log(self.workspace, path):
                    return
                event = dict(time=now(), session=self.data["id"], model=self.data["model"],
                             manual=report.manual, before=report.before, seconds=round(elapsed, 3),
                             **report.diagnostics)
                line = json.dumps(self.redact.value(event), ensure_ascii=False)
                previous = []
                if path.exists() and path.stat().st_size <= 512 * 1024:
                    previous = path.read_text(encoding="utf-8").splitlines()[:199]
                if len(line.encode("utf-8")) < 512 * 1024:
                    write_private(path, "\n".join(_compact_lines(line, previous)) + "\n")
        except (OSError, ValueError, RuntimeError):
            # A busy or unavailable diagnostic log must not disrupt a checkpoint.
            pass

    def append(self, message, *, counts=None):
        self._ensure_writer()
        if self._new_epoch:
            epochs = self.data.setdefault('runtime_epochs', [])
            epochs.append(dict(start=len(self.messages), agent_version=__version__, at=now(),
                               **shell_info(shell_description())))
            self._new_epoch = False
            self.dirty = True  # Persist the boundary once, not in every journal entry.
        self._message_time(message)
        self.messages.append(self.redact.value(message))
        first = len(self.messages) == 1 and message["role"] == "user" and not self.data.get("title")
        if first:
            prompt = self.messages[0]["content"]
            if message.get("images"):
                prompt = prompt.rsplit("\n[附件 #", 1)[0]
            self.data.update(title=_short_title(prompt) or "附件", title_source="prompt")
        self._persist_message(message, counts)
        if self.on_message:
            self.on_message(prompt if first else None)

    def _message_time(self, message):
        timestamp = now()
        if not self.messages:
            self.data["created_at"] = timestamp
        self.data["last_message_at"] = timestamp
        if message["role"] == "user" and not str(message.get("content")).startswith("MiniAgent runtime:"):
            self.data["last_user_input_at"] = timestamp

    def _persist_message(self, message, counts):
        if counts is not None:
            self.data.setdefault("message_usage", {})[str(len(self.messages) - 1)] = counts
        if message.get("images") and "active_turn" in self.data:
            turn = self.data['active_turn']
            if previous := turn.get('image_id'):
                turn.setdefault('earlier_image_ids', []).append(previous)
            turn['image_id'] = len(self.messages)
        if not self.enabled:
            return
        checkpoint = self.dirty or not self.path.exists()
        self.dirty = True
        if checkpoint:
            self.save()
            if len(self.messages) == 1:
                log_event(self, "session_created")
            return
        sequence = self.data.get('_journal_seq', 0) + 1
        self.data.update(_journal_seq=sequence, updated_at=now())
        state = {key: self.data[key] for key in JOURNAL_FIELDS if key in self.data}
        event = {'seq': sequence, 'message': self.messages[-1], 'state': state}
        if counts is not None:
            event["message_usage"] = counts
        # Only the active turn can change between appends.
        key = str((self.data.get("active_turn") or {}).get("start"))
        if key in self.data.get("turn_usage", {}):
            event["turn_usage"] = {key: self.data["turn_usage"][key]}
        event = self.redact.value(event)
        fd = os.open(journal_path(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8', newline='\n') as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        self.dirty = False
        self._pending_appends += 1
        if self._pending_appends >= 32:
            self.save()

    def record_traffic(self, sent, received):
        totals = self.data["usage"].copy()
        totals["sent_bytes"] = totals.get("sent_bytes", 0) + sent
        totals["received_bytes"] = totals.get("received_bytes", 0) + received
        self.data["usage"] = totals

    def record_usage(self, usage, *, compact=False, manual=False):
        totals = self.data["usage"].copy()
        counts = usage_counts(usage)
        if not manual:
            goals.account(self, counts)
        add_usage(totals, counts)
        if compact:
            compression = totals.get("compression", {}).copy()
            add_usage(compression, counts)
            totals["compression"] = compression
        self.data["usage"] = totals
        start = (self.data.get("active_turn") or {}).get("start")
        if manual or type(start) is not int or not 0 <= start < len(self.messages):
            return
        row = self.data.setdefault("turn_usage", {}).setdefault(str(start), {})
        row["requests"] = row.get("requests", 0) + 1
        if compact:
            row["compactions"] = row.get("compactions", 0) + 1
        add_usage(row, counts)

    def active_refs(self):
        """Stable one-based archive IDs, followed by the uncompressed tail."""
        refs = {i: ranges for i, ranges in self.data.get("context_refs", [])}
        refs.update((i, None) for i in range(self.data["context_start"] + 1, len(self.messages) + 1))
        return refs

    def legacy_turn(self):
        jobs = {}
        messages = self.messages
        start = 0
        for index, message in enumerate(messages):
            if message.get('phase') == 'final_answer' and not message.get('completion_deferred'):
                start = index + 1
        for message in messages[start:]:
            if message['role'] != 'tool':
                continue
            try:
                result = json.loads(message['content'])
            except ValueError:
                continue
            if isinstance(result, dict) and isinstance(result.get('job_id'), str):
                if result.get('complete') or result.get('error_code') == 'UNKNOWN_JOB':
                    jobs.pop(result['job_id'], None)
                elif result.get('purpose') == 'task' and result.get('complete') is False:
                    jobs[result['job_id']] = None
        return {'jobs': list(jobs), 'start': start}

    def active_messages(self):
        from .compaction import excerpt, failure_message
        history = [excerpt(self.messages[i-1], r) for i,r in self.active_refs().items()]
        if observation := self.data.get("context_observation"):
            history.insert(len(self.data["context_refs"]), {"role": "user", "content": observation})
        if self.data.get("context_failure"):
            history.insert(0, failure_message())

        if self.data["summary"]:
            return [self.memory_message(self.data["summary"]), *history]
        return list(history)

    @staticmethod
    def memory_message(summary):
        return {"role": "user", "content": "Memory of earlier work (inspect actual state before acting):\n" + summary}

    def repair(self, status="interrupted"):
        self.data["messages"] = validate_and_repair(self.messages)
        self.data["status"] = status
        self.save()

    def recent_logs(self, limit=10):
        path = workspace_root(self.workspace) / COMPACT_LOG
        if not path.exists():
            return []
        if not safe_compact_log(self.workspace, path) or path.stat().st_size > 512 * 1024:
            raise ValueError("诊断日志路径或大小无效")
        return [self.redact(line) for line in path.read_text(encoding="utf-8").splitlines()[:limit]]

    def list_saved(self, *, all_sessions=False, searchable=False):
        if not self.directory.exists():
            return []
        items = []
        for path in sorted(self.directory.glob("*.json"), reverse=True):
            if path.is_symlink():
                continue
            try:
                data = read_checkpoint(path)
                if not isinstance(data.get("workspace"), str) or Path(data["workspace"]) != self.workspace:
                    continue
                if data.get("id") != path.stem or not re.fullmatch(r"[A-Za-z0-9_-]+", path.stem):
                    continue
                if not all_sessions and (not data["messages"] or data.get("archived")):
                    continue
                row = self._listing(path, data)
                if searchable:
                    row["search"] = _conversation_text(data["messages"])
                items.append(row)
            except (ValueError, OSError, AttributeError, TypeError):
                continue
        return sorted(items, key=_activity_time, reverse=True)

    def _listing(self, path, data):
        title = data.get("title") or next((m.get("content", "") for m in data["messages"]
                      if isinstance(m, dict) and m.get("role") == "user"), "")
        if not isinstance(title, str) or not isinstance(data.get("updated_at", ""), str):
            raise ValueError("Invalid session metadata")
        stamp = data.get("last_message_at") or data.get("updated_at", "")
        usage = data.get("usage") or {}
        return dict(id=path.stem, updated_at=str(stamp), title=" ".join(self.redact(title).split())[:90],
                          archived=bool(data.get("archived")), count=len(data["messages"]),
                          status=data.get("status"), model=data.get("model"),
                          tokens=sum(usage.get(k) or 0 for k in ("prompt", "completion")))

    def _resolve_id(self, identifier):
        if identifier == "latest":
            items = self.list_saved()
            if not items:
                raise ValueError("No saved sessions in this project")
            identifier = items[0]["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
            raise ValueError("Use a session ID from /sessions")
        if not (self.directory / f"{identifier}.json").is_file():
            matches = [r["id"] for r in self.list_saved(all_sessions=True)
                       if r["id"].startswith(identifier) or r["id"].split("-")[-1].startswith(identifier)]
            if len(matches) > 1:
                raise ValueError("会话 ID 不唯一，请输入更多字符。")
            if not matches:
                raise FileNotFoundError(f"No saved session: {identifier}")
            return matches[0]
        return identifier

    def _should_checkpoint(self):
        return journal_path(self.path).exists() or self.data.get("status") == "interrupted" and (
            read_checkpoint(self.path) != self.data)

    def _needs_lock(self, identifier):
        return self._writer is None or self.data["id"] != identifier

    def _load_writer(self, pending, identifier, view, follow_busy):
        if view or not self.enabled:
            return None, view
        if not self._needs_lock(identifier):
            return self._writer, False
        try:
            return pending.enter_context(self._acquire_writer(identifier)), False
        except ValueError as error:
            if not follow_busy or not isinstance(error.__cause__, LockBusyError):
                raise
            return None, True

    def load(self, identifier, *, save_current=False, view=False, follow_busy=False):
        if self._closed:
            raise ValueError("Session is closed")
        identifier = self._resolve_id(identifier)
        if save_current:
            self.flush()
        explicit_view = view
        with ExitStack() as pending:
            writer, view = self._load_writer(pending, identifier, view, follow_busy)
            data = self._read_session(identifier, live=view)
            previous = self.data, self._writer, self.viewer, self._pending_appends, self.dirty, self.shared
            self.data, self._writer, self.viewer = data, writer, view
            self.shared = False
            self._pending_appends, self.dirty = 0, False
            try:
                if writer and self._should_checkpoint():
                    self.save(preserve_time=True)
            except BaseException:
                self.data, self._writer, self.viewer, self._pending_appends, self.dirty, self.shared = previous
                raise
            pending.pop_all()
        if previous[1] is not None and writer is not previous[1]:
            previous[1].close()
        self._new_epoch = True
        self.follow_busy = view and not explicit_view
        return self

    def _read_session(self, identifier, *, live=False, incremental=False):
        path = self.directory / f"{identifier}.json"
        if incremental:
            # Journal-only changes append messages and update usage maps.
            data = {**self.data, "messages": self.messages.copy()}
            for key in ("turn_usage", "message_usage"):
                if key in data:
                    data[key] = data[key].copy()
            read_journal(path, data)
        else:
            data = read_checkpoint(path)
        return self._validate_session(data, identifier, live)

    def _validate_session(self, data, identifier, live):
        if not isinstance(data, dict) or data.get("version") != 1 or data.get("id") != identifier:
            raise ValueError("Unsupported or invalid session")
        if not isinstance(data.get("workspace"), str) or Path(data["workspace"]).resolve() != self.workspace:
            raise ValueError("Session belongs to another workspace")
        if not isinstance(data.get('runtime_epochs', []), list):
            raise ValueError('Invalid runtime epochs')
        messages = validate_and_repair(data.get("messages"), live=live)
        validate_attachments(messages)
        # Legacy DeepSeek Responses sessions predate per-message display flags.
        if data.get("provider") == "deepseek":
            for message in messages:
                if _legacy_reasoning(message):
                    message.setdefault("deepseek_thinking", True)
        self._restore_context(data, messages)
        self._check_usage(data, messages)
        goals.restore(data, live)
        if not isinstance(data.get("draft", ""), str):
            raise ValueError("Invalid session draft")
        if live:
            data.pop("draft", None)
            return self.redact.value(data)
        if data.get("status") in ("running", "waiting_jobs"):
            data["status"] = "interrupted"
        elif data.get("status") not in ("interrupted", "limit", "awaiting_model", "stalled"):
            data["status"] = "resumed"
        return self.redact.value(data)

    @staticmethod
    def _restore_context(data, messages):
        start = data.get("context_start", 0)
        preview_until = data.get("context_preview_until", start)
        if (not isinstance(data.get("summary", ""), str)
                or any(type(index) is not int or not 0 <= index <= len(messages)
                       or (index < len(messages) and messages[index]["role"] == "tool")
                       for index in (start, preview_until))):
            raise ValueError("Invalid session context boundary")
        from .compaction import restore_refs
        if not isinstance(data.get("context_observation", ""), str) or (
                data.get("context_observation") and "context_refs" not in data):
            raise ValueError("Invalid saved tool observation")
        restore_refs(messages, data, start)
        data["messages"] = messages
        data["context_start"] = start
        data["context_preview_until"] = max(start, preview_until)
        data.setdefault("summary", "")

    @staticmethod
    def _check_usage(data, messages):
        usage = data.setdefault("usage", {"partial_history": bool(messages)})
        if not isinstance(usage, dict) or type(usage.get("partial_history", False)) is not bool:
            raise ValueError("Invalid session usage")
        _validate_message_usage(data.get("message_usage", {}), messages)
        turns = data.get("turn_usage", {})
        if not isinstance(turns, dict):
            raise ValueError("Invalid turn usage")
        for key, row in turns.items():
            if (not re.fullmatch(r"0|[1-9][0-9]{0,8}", key) or int(key) >= len(messages)
                    or not isinstance(row, dict) or type(row.get("requests")) is not int
                    or type(row.get("compactions", 0)) is not int
                    or not 0 <= row.get("compactions", 0) <= row["requests"] or row["requests"] < 1):
                raise ValueError("Invalid turn usage entry")
        for totals in (usage, usage.get("compression", {}), *turns.values()):
            _validate_totals(totals)


def _validate_totals(totals):
    if not isinstance(totals, dict):
        raise ValueError("Invalid session usage totals")
    for key in ("prompt", "completion", "cached", "reasoning", "sent_bytes", "received_bytes"):
        value = totals.get(key, 0)
        if type(value) is not int or value < 0 or type(totals.get(key + "_missing", False)) is not bool:
            raise ValueError("Invalid session usage count")


def validate_attachments(messages):
    for message in messages:
        if {"input_images", "tool_image_url", "tool_audio_url"}.intersection(message):
            raise ValueError("Wire-format media cannot be restored from history")
        if "tool_audio" in message:
            if message["role"] != "tool" or "tool_image" in message:
                raise ValueError("Audio requires a separate tool message")
            validate_tool_audio(message["tool_audio"])
        if "images" in message:
            if message["role"] != "user":
                raise ValueError("Images require a user message")
            validate_refs(message["images"])
        if "tool_image" in message:
            if message["role"] != "tool":
                raise ValueError("Tool images require a tool message")
            validate_tool_image(message["tool_image"])
