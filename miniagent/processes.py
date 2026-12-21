"""Bounded shell jobs owned by one MiniAgent run.

The working-directory check and destructive-Git guard are conveniences, not a
sandbox. An approved shell command has the operating-system user's privileges.
"""

from __future__ import annotations

import codecs
import ctypes
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from typing import Callable
import uuid

from .tool_errors import tool_failure


MAX_CAPTURE_BYTES = 1024 * 1024
RUNNING_OUTPUT_BYTES = 2 * 1024
SUCCESS_OUTPUT_BYTES = 4 * 1024
FAILURE_OUTPUT_BYTES = 8 * 1024
MAX_JOBS = 32


def shell_description() -> str:
    """Return the executable used for command tools, not the parent terminal."""
    if os.name == "nt":
        return (shutil.which("pwsh") or shutil.which("powershell")
                or os.environ.get("COMSPEC", "cmd.exe"))
    return shutil.which("sh") or "/bin/sh"


def _shell_arguments(shell: str, command: str) -> list[str]:
    if os.name != "nt":
        return [shell, "-c", command]
    if Path(shell).stem.lower() in {"pwsh", "powershell"}:
        # PowerShell 5 defaults to legacy encodings. Use a consistent UTF-8
        # boundary for its own output and for native programs attached to it.
        prefix = ("[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
                  "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                  "$OutputEncoding = [Console]::OutputEncoding; "
                  "$ErrorActionPreference = 'Stop'; $global:LASTEXITCODE = 0;\n")
        return [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                prefix + command + "\nexit $LASTEXITCODE"]
    return [shell, "/d", "/s", "/c", command]


class _WindowsJob:
    """A kernel job keeps descendants attached, including after shell exit."""

    def __init__(self) -> None:
        from ctypes import wintypes

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.AssignProcessToJobObject.restype = wintypes.BOOL
        self.api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.api.TerminateJobObject.restype = wintypes.BOOL
        self.api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                     ctypes.c_void_p, wintypes.DWORD]
        self.api.SetInformationJobObject.restype = wintypes.BOOL
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.CloseHandle.restype = wintypes.BOOL
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.api.CloseHandle(self.handle)
            self.handle = None
            raise error

    def attach_and_resume(self, process: subprocess.Popen) -> None:
        from ctypes import wintypes

        if not self.api.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

        # Popen closes its primary thread handle. Find it while the new process
        # is still suspended, attach the process to our job, and only then run it.
        class ThreadEntry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                        ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                        ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                        ("dwFlags", wintypes.DWORD)]

        api = self.api
        api.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        api.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        api.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
        api.Thread32First.restype = wintypes.BOOL
        api.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
        api.Thread32Next.restype = wintypes.BOOL
        api.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenThread.restype = wintypes.HANDLE
        api.ResumeThread.argtypes = [wintypes.HANDLE]
        api.ResumeThread.restype = wintypes.DWORD
        snapshot = api.CreateToolhelp32Snapshot(4, 0)  # TH32CS_SNAPTHREAD
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            more = api.Thread32First(snapshot, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == process.pid:
                    thread = api.OpenThread(2, False, entry.th32ThreadID)  # THREAD_SUSPEND_RESUME
                    if not thread:
                        raise ctypes.WinError(ctypes.get_last_error())
                    try:
                        if api.ResumeThread(thread) == 0xFFFFFFFF:
                            raise ctypes.WinError(ctypes.get_last_error())
                        return
                    finally:
                        api.CloseHandle(thread)
                more = api.Thread32Next(snapshot, ctypes.byref(entry))
            raise OSError("Could not find the suspended shell thread")
        finally:
            api.CloseHandle(snapshot)

    def stop(self) -> None:
        if self.handle:
            self.api.TerminateJobObject(self.handle, 1)
            self.api.CloseHandle(self.handle)
            self.handle = None


class _Job:
    def __init__(self, job_id: str, process: subprocess.Popen, cwd: Path,
                 timeout: float, windows_job: _WindowsJob | None) -> None:
        self.job_id = job_id
        self.process = process
        self.cwd = cwd
        self.timeout = timeout
        self.windows_job = windows_job
        self.started = time.monotonic()
        self.ended: float | None = None
        self.output = bytearray()
        self.tail = bytearray()
        self.total_bytes = 0
        self.command = ""
        self.purpose = "task"
        self.observed_complete = False
        self.poll_offset = 0
        self.dropped_bytes = 0
        self.reason: str | None = None
        self.capture_error: str | None = None
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.kill_lock = threading.Lock()
        self.done = threading.Event()
        self.reader: threading.Thread | None = None
        self.monitor: threading.Thread | None = None


class ProcessManager:
    """Run approved shell commands; job IDs are valid only in this instance.

    Output offsets count UTF-8 bytes after secret redaction. At most 1 MiB is
    retained per job (head plus rolling tail). Pages default to 16 KiB. Older completed
    jobs are evicted when the 32-job limit is reached. No output log is written.
    """

    def __init__(self, workspace: Path, approve: Callable[[str, str], bool],
                 redact: Callable[[str], str], secrets: tuple[str, ...] = ()) -> None:
        self.workspace = Path(workspace).resolve()
        self.shell = shell_description()
        self.approve = approve
        self.redact = redact
        self.secrets = tuple(sorted({s for s in secrets if s}, key=len, reverse=True))
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        self.turn_wait_ms: float | None = None
        self.wait_for_tasks = False
        self.followup_pending: Callable[[], bool] | None = None
        self.followup_interrupted_wait = False

    def _safe(self, value: str) -> str:
        for secret in self.secrets:
            value = value.replace(secret, "[REDACTED]")
        return self.redact(value)

    def _error(self, message: str, code: str = "INVALID_ARGUMENT", **extra: object) -> dict:
        return tool_failure(code, self._safe(message), **extra)

    @staticmethod
    def _output_options(wait_ms: int, max_output_bytes: int | None, max_wait_ms: int = 60_000) -> bool:
        return (type(wait_ms) is int and 0 <= wait_ms <= max_wait_ms
                and (max_output_bytes is None
                     or type(max_output_bytes) is int and 256 <= max_output_bytes <= 65_536))

    def _wait(self, job: _Job, wait_ms: float, offset: int | None = None,
              *, budgeted: bool = True) -> None:
        started = time.monotonic()
        budget = self.turn_wait_ms if budgeted else None
        if budget is not None:
            wait_ms = min(wait_ms, budget)
        try:
            self._wait_until(job, started + wait_ms / 1000, offset)
        finally:
            if budget is not None and wait_ms > 0:
                self.turn_wait_ms = max(0, budget - (time.monotonic() - started) * 1000)

    def _wait_until(self, job: _Job, deadline: float, offset: int | None) -> None:
        followup = self.followup_pending
        while True:
            event = getattr(self, "cancel_event", None)
            if event is not None and event.is_set():
                if getattr(event, "keep_jobs", False):
                    return  # Record the job ID and output before pausing the turn.
                scope = getattr(event, 'job_ids', None)
                if scope is None or job.job_id in scope:
                    self._cancel(job)
                raise KeyboardInterrupt()
            pending = followup is not None and followup()
            with job.changed:
                if job.done.is_set() or (offset is not None and job.total_bytes > offset):
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                if pending:
                    self.followup_interrupted_wait = True
                    return
                # Output and completion signal the condition. Cancellation
                # and queued input are checked at bounded intervals.
                job.changed.wait(min(0.25, remaining) if event is not None or followup is not None else remaining)

    def _environment(self) -> dict[str, str]:
        current_secrets = (*self.secrets, *getattr(self.redact, "secrets", ()))
        environment = {key: value for key, value in os.environ.items()
                       if not re.search(r"api[_-]?key", key, re.IGNORECASE)
                       and not any(secret in value for secret in current_secrets)}
        environment["PYTHONIOENCODING"] = "utf-8"
        return environment

    @staticmethod
    def _destructive_git(command: str) -> bool:
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
            lexer.whitespace_split = True
            lexer.commenters = ""
            tokens = list(lexer)
        except ValueError:
            # Malformed quoting is left to the shell; retain a conservative
            # fallback for obvious destructive operations.
            tokens = command.replace(";", " ; ").split()
        for index, token in enumerate(tokens):
            if token.replace("\\", "/").rsplit("/", 1)[-1].lower() not in {"git", "git.exe"}:
                continue
            arguments = []
            for argument in tokens[index + 1:]:
                if argument and all(char in ";&|\n" for char in argument):
                    break
                arguments.append(argument)
            for subindex, subcommand in enumerate(arguments):
                if subcommand not in {"reset", "clean", "checkout", "restore"}:
                    continue
                rest = arguments[subindex + 1:]
                if subcommand == "reset" and "--hard" in rest:
                    return True
                if subcommand == "clean" and any(arg == "--force" or
                        (arg.startswith("-") and not arg.startswith("--") and "f" in arg[1:])
                        for arg in rest):
                    return True
                if subcommand in {"checkout", "restore"} and any(arg in {".", "./", ".\\", ":/"} for arg in rest):
                    return True
                break
        return False

    def run(self, command: str, cwd: str = ".", timeout: float = 600,
            background: bool = False, yield_time_ms: int = 10_000,
            max_output_bytes: int | None = None, purpose: str = "task",
            output_mode: str | None = None) -> dict:
        cancel_event = getattr(self, "cancel_event", None)
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt()
        if self._closed:
            return self._error("This process manager has been closed.", "EXECUTION_FAILED")
        if purpose not in ("task", "service", "launch"):
            return self._error("purpose must be task, service or launch.")
        if output_mode not in (None, "page", "head", "tail", "head_tail"):
            return self._error("output_mode must be page, head, tail or head_tail.")
        if not self._output_options(yield_time_ms, max_output_bytes):
            return self._error("yield_time_ms must be 0..60000 and max_output_bytes must be 256..65536 integers.")
        if not isinstance(command, str) or not command.strip():
            return self._error("command must be a nonempty string.")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 86400:
            return self._error("timeout must be a positive number of seconds, at most 86400 (one day).")
        if not isinstance(background, bool):
            return self._error("background must be a boolean.")
        if cwd is not None and not isinstance(cwd, str):
            return self._error("cwd must be a path string.")
        try:
            directory = (self.workspace / (cwd or ".")).resolve()
            directory.relative_to(self.workspace)
            if not directory.is_dir():
                return self._error("cwd must be an existing directory.", "NOT_FOUND")
        except (ValueError, OSError, RuntimeError) as exc:
            return self._error(f"cwd must resolve inside the workspace: {exc}", "PATH_DENIED")
        if self._destructive_git(command):
            return self._error("Refused a destructive Git operation. Run it yourself if intended; MiniAgent preserves existing work.", "COMMAND_DENIED")
        try:
            approved = self.approve("shell", self._safe(f"cwd: {directory}\ncommand: {command}"))
        except Exception as exc:
            return self._error(f"Command approval failed: {exc}", "APPROVAL_FAILED")
        if not approved:
            return self._error("Shell command was not approved.", "APPROVAL_DENIED", denied=True)
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt()
        if len(self._jobs) >= MAX_JOBS:
            oldest = next((key for key, job in self._jobs.items()
                           if job.done.is_set() and (job.observed_complete or job.purpose != "task")), None)
            if oldest is None:
                return self._error(f"All {MAX_JOBS} job slots are active; cancel or wait for a job first.", "JOB_LIMIT")
            del self._jobs[oldest]

        process = None
        windows_job = None
        job = None
        try:
            options: dict = {"start_new_session": True} if os.name != "nt" else {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | 4}  # CREATE_SUSPENDED
            if os.name == "nt":
                windows_job = _WindowsJob()
            process = subprocess.Popen(_shell_arguments(self.shell, command), shell=False, cwd=directory,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, env=self._environment(),
                                       bufsize=0, **options)
            if windows_job is not None:
                windows_job.attach_and_resume(process)
            job_id = uuid.uuid4().hex[:12]
            job = _Job(job_id, process, directory, float(timeout), windows_job)
            job.purpose = purpose
            job.command = " ".join(self._safe(command).split())[:120]
            self._jobs[job_id] = job
            job.reader = threading.Thread(target=self._capture, args=(job,), daemon=True)
            job.monitor = threading.Thread(target=self._watch, args=(job,), daemon=True)
            job.reader.start()
            job.monitor.start()
            on_started = getattr(self, 'on_started', None)
            if on_started is not None:
                on_started(job_id)
            # Once the notice threshold is exhausted the agent already waits
            # for required jobs before requesting the model. Keep the initial
            # observation window so short commands need no synthetic poll.
            self._wait(job, 0 if background or purpose == "launch" else yield_time_ms,
                       budgeted=not (purpose == "task" and self.turn_wait_ms == 0))
            result = self._observe(job, 0, max_output_bytes, output_mode)
            job.poll_offset = result.get("output_tail_end_offset", result.get("next_offset", 0))
            return result
        except BaseException as exc:
            if job is not None:
                self._cancel(job)
            elif process is not None:
                if windows_job is not None:
                    windows_job.stop()
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if process.poll() is None:
                    process.kill()
                process.wait()
                if process.stdout:
                    process.stdout.close()
            elif windows_job is not None:
                windows_job.stop()
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            return self._error(f"Could not execute command: {exc}", "EXECUTION_FAILED")

    def _append(self, job: _Job, text: str) -> None:
        data = self._safe(text).encode("utf-8")
        with job.lock:
            job.total_bytes += len(data)
            if data:
                job.changed.notify_all()
            if not job.tail and not job.dropped_bytes and len(job.output) + len(data) <= MAX_CAPTURE_BYTES:
                job.output.extend(data)
                return
            if not job.tail and not job.dropped_bytes:
                job.output.extend(data)
                data = b""
                head_end = len(job.output[:MAX_CAPTURE_BYTES // 2].decode("utf-8", errors="ignore").encode("utf-8"))
                job.tail.extend(job.output[head_end:])
                del job.output[head_end:]
            job.tail.extend(data)
            capacity = MAX_CAPTURE_BYTES - len(job.output)
            trim = max(0, len(job.tail) - capacity)
            while trim < len(job.tail) and job.tail[trim] & 0xC0 == 0x80:
                trim += 1
            del job.tail[:trim]
            job.dropped_bytes = job.total_bytes - len(job.output) - len(job.tail)

    def _capture(self, job: _Job) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        try:
            assert job.process.stdout is not None
            while True:
                chunk = job.process.stdout.read(4096)
                if not chunk:
                    pending += decoder.decode(b"", final=True)
                    self._append(job, pending)
                    break
                pending = self._safe(pending + decoder.decode(chunk))
                cut = len(pending)
                # Retain only a suffix that could become a secret. Holding an
                # arbitrary fixed tail would hide short progress messages until
                # the process exits, even when they contain no secret prefix.
                for secret in self.secrets:
                    for length in range(min(len(secret) - 1, len(pending)), 0, -1):
                        if pending.endswith(secret[:length]):
                            cut = min(cut, len(pending) - length)
                            break
                if cut:
                    self._append(job, pending[:cut])
                    pending = pending[cut:]
        except Exception as exc:
            with job.lock:
                job.capture_error = self._safe(f"Output capture failed: {exc}")
        finally:
            if job.process.stdout:
                job.process.stdout.close()

    @staticmethod
    def _stop_tree(job: _Job) -> None:
        with job.kill_lock:
            if job.windows_job is not None:
                job.windows_job.stop()
            else:
                try:
                    os.killpg(job.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def _watch(self, job: _Job) -> None:
        try:
            try:
                job.process.wait(timeout=max(0.001, job.timeout - (time.monotonic() - job.started)))
            except subprocess.TimeoutExpired:
                with job.lock:
                    if job.reason is None:
                        job.reason = "timed_out"
            finally:
                # A shell can exit while its descendants still hold stdout.
                # The job owns those descendants and cleans them up as well.
                self._stop_tree(job)
                job.process.wait()
                if job.reader is not None:
                    job.reader.join(timeout=3)
        finally:
            with job.lock:
                job.ended = time.monotonic()
                job.done.set()
                job.changed.notify_all()

    def _result(self, job: _Job, offset: int, max_output_bytes: int | None = None,
                output_mode: str | None = None, *, incremental: bool = False) -> dict:
        with job.lock:
            size = job.total_bytes
            if offset > size:
                return self._error("offset exceeds the output; use next_offset from a previous result.", "INVALID_OFFSET", job_id=job.job_id)
            complete = job.done.is_set()
            status = (job.reason or "completed") if complete else "running"
            code = job.process.returncode if complete else None
            ok = job.capture_error is None and status not in {"timed_out", "cancelled"} and code in (None, 0)
            if max_output_bytes is None:
                max_output_bytes = RUNNING_OUTPUT_BYTES
                if complete:
                    max_output_bytes = SUCCESS_OUTPUT_BYTES if ok else FAILURE_OUTPUT_BYTES
            if output_mode is None:
                output_mode = "head_tail" if complete else "tail"
            head_end, tail_start = len(job.output), size - len(job.tail)
            requested_offset = offset
            tail_preview = output_mode == "head_tail" and size > max_output_bytes
            if output_mode == "tail":
                latest = job.tail if job.dropped_bytes else job.output
                text = bytes(latest[-max_output_bytes:]).decode("utf-8", errors="ignore")
                offset = size - len(text.encode("utf-8"))
            else:
                if head_end <= offset < tail_start:
                    offset = tail_start
                segment, start = (job.output, 0) if offset < head_end else (job.tail, tail_start)
                local = offset - start
                if local < len(segment) and segment[local] & 0xC0 == 0x80:
                    return self._error("offset splits a UTF-8 character; use next_offset from a previous result.", "INVALID_OFFSET", job_id=job.job_id)
                tail_preview |= (output_mode == "page" and not incremental
                                 and bool(job.dropped_bytes and offset < head_end))
                page_budget = max_output_bytes
                if tail_preview:
                    page_budget //= 4 if output_mode == "head_tail" and not ok else 2
                text = bytes(segment[local:local + page_budget]).decode("utf-8", errors="ignore")
            end = offset + len(text.encode("utf-8"))
            elapsed = (job.ended if job.ended is not None else time.monotonic()) - job.started
            result = {"ok": ok,
                      "job_id": job.job_id, "status": status, "complete": complete, "purpose": job.purpose,
                      "output": self._safe(text), "exit_code": code,
                      "elapsed": round(elapsed, 3), "timeout": job.timeout,
                      "remaining": round(max(0, job.timeout - elapsed), 3) if not complete else 0,
                      "cwd": self._safe(str(job.cwd)), "offset": offset, "next_offset": end,
                      "has_more": end < size,
                      "truncated": (output_mode == "tail" and offset > 0) or end < size or job.dropped_bytes > 0,
                      "captured_bytes": head_end + len(job.tail), "total_bytes": size,
                      "head_end_offset": head_end, "tail_start_offset": tail_start,
                      "dropped_bytes": job.dropped_bytes,
                      "output_limit_reached": job.dropped_bytes > 0}
            if job.dropped_bytes:
                result["omitted_range"] = {"start": head_end, "end": tail_start}
            if output_mode != "page":
                result["output_mode"] = output_mode
            if output_mode == "page" and offset != requested_offset:
                result["skipped_range"] = {"start": requested_offset, "end": offset}
            if tail_preview:
                latest = job.tail if job.dropped_bytes else job.output
                preview = bytes(latest[-(max_output_bytes - (end - offset)):]).decode("utf-8", errors="ignore")
                result.update(output_tail=preview, output_tail_offset=size - len(preview.encode("utf-8")),
                              output_tail_end_offset=size)
            if job.capture_error:
                result.update(self._error(job.capture_error, "OUTPUT_CAPTURE_FAILED"))
            elif status in {"timed_out", "cancelled"}:
                error_code = "COMMAND_TIMEOUT" if status == "timed_out" else "COMMAND_CANCELLED"
                message = (f"Command exceeded its total runtime limit of {job.timeout:g} seconds; "
                           "the process tree was terminated." if status == "timed_out"
                           else "Command cancelled.")
                result.update(self._error(message, error_code))
            elif complete and code != 0:
                result.update(self._error(f"Command exited with code {code}.", "COMMAND_FAILED"))
            return result

    def poll(self, job_id: str, offset: int | None = None, wait_ms: int | None = None,
             max_output_bytes: int | None = None, output_mode: str | None = None,
             wait_for_completion: bool | None = None) -> dict:
        if not isinstance(job_id, str) or job_id not in self._jobs:
            return self._error("Unknown job ID in this run. Its previous outcome is uncertain; the command has not been replayed.",
                               "UNKNOWN_JOB", uncertain=True, job_id=job_id if isinstance(job_id, str) else None)
        job = self._jobs[job_id]
        incremental = offset is None and output_mode is None
        until_exit = (wait_ms is None and job.purpose == "task"
                      and (wait_for_completion is True or self.wait_for_tasks and incremental
                           and wait_for_completion is None))
        # Explicit cursors and views keep their streaming behavior by default.
        if wait_for_completion is None:
            wait_for_completion = incremental
        if output_mode is None:
            output_mode = "page"
        if offset is None:
            offset = job.poll_offset if incremental else 0
        if wait_ms is None:
            wait_ms = 5_000 if wait_for_completion else 1000
            if wait_for_completion and self.turn_wait_ms is not None and job.purpose == "task":
                wait_ms = math.ceil(self.turn_wait_ms)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return self._error("offset must be a nonnegative byte offset.", "INVALID_OFFSET")
        if not self._output_options(wait_ms, max_output_bytes, max_wait_ms=300_000):
            return self._error("wait_ms must be 0..300000 and max_output_bytes must be 256..65536 integers.")
        if output_mode not in (None, "page", "head", "tail", "head_tail") or type(wait_for_completion) is not bool:
            return self._error("Use output_mode page, head, tail or head_tail and a boolean wait_for_completion.")
        if output_mode != "page" and offset:
            return self._error("A nonzero offset requires output_mode=page.", "INVALID_OFFSET")
        if output_mode == "page":
            if not incremental:
                initial = self._result(job, offset, max_output_bytes, output_mode)
                if initial.get("error_code") == "INVALID_OFFSET":
                    return initial
            wait_offset = offset
        else:
            with job.lock:
                wait_offset = job.total_bytes
        if until_exit:
            # Allow bounded cleanup of the process tree and output reader
            # after the process deadline.
            wait_ms = max(0, (job.started + job.timeout - time.monotonic()) * 1000) + 5000
        self._wait(job, wait_ms, None if wait_for_completion else wait_offset, budgeted=not until_exit)
        result = self._observe(job, offset, max_output_bytes, output_mode, incremental=incremental)
        if incremental:
            job.poll_offset = result.get("next_offset", job.poll_offset)
        return result

    def _observe(self, job: _Job, offset: int, max_output_bytes: int | None = None,
                 output_mode: str | None = None, *, incremental: bool = False) -> dict:
        result = self._result(job, offset, max_output_bytes, output_mode, incremental=incremental)
        if result.get("complete"):
            job.observed_complete = True
        return result

    def completion_blockers(self) -> list[dict]:
        """Terminal state must have been returned by a tool, not merely reached."""
        return [{"job_id": job.job_id, "status": "running" if not job.done.is_set() else "unobserved",
                 "next_action": "Call poll_command with this job_id to observe the exit code."}
                for job in self._jobs.values() if job.purpose == "task" and not job.observed_complete]

    def wait_for_job(self, job_id: str, wait_ms: float | None = None) -> bool:
        """Wait for notification without acknowledging or consuming a result."""
        job = self._jobs.get(job_id)
        if job is None:
            return True  # The normal poll path will report UNKNOWN_JOB.
        deadline = job.started + job.timeout + 5
        if wait_ms is not None:
            deadline = min(deadline, time.monotonic() + wait_ms / 1000)
        self._wait_until(job, deadline, None)
        event = getattr(self, "cancel_event", None)
        if event is not None and event.is_set():
            raise KeyboardInterrupt()
        return job.done.is_set()

    @property
    def has_jobs(self) -> bool:
        return bool(self._jobs)

    def list_jobs(self) -> list[dict]:
        """Snapshot retained jobs without advancing output or observing exits."""
        return [dict(self.display_status(job.job_id), purpose=job.purpose, command=job.command)
                for job in reversed(self._jobs.values())]

    def display_status(self, job_id: str) -> dict:
        """UI-only snapshot: never consume output or acknowledge completion."""
        job = self._jobs.get(job_id)
        if job is None:
            return {}
        with job.lock:
            complete = job.done.is_set()
            elapsed = (job.ended if job.ended is not None else time.monotonic()) - job.started
            status = (job.reason or 'completed') if complete else 'running'
            code = job.process.returncode if complete else None
            return {'job_id': job_id, 'status': status, 'complete': complete,
                    'exit_code': code, 'elapsed': round(elapsed, 1), 'timeout': job.timeout,
                    'remaining': round(max(0, job.timeout - elapsed), 1) if not complete else 0,
                    'ok': job.capture_error is None and status not in {'timed_out', 'cancelled'} and code in (None, 0)}

    def _cancel(self, job: _Job) -> None:
        if job.done.is_set():
            return
        with job.lock:
            if job.reason is None:
                job.reason = "cancelled"
        self._stop_tree(job)
        job.process.wait()
        # No monitor exists if thread creation failed during startup.
        if job.monitor is None or job.monitor.ident is None:
            if job.reader is not None and job.reader.ident is not None:
                job.reader.join(timeout=3)
            elif job.process.stdout:
                job.process.stdout.close()
            with job.lock:
                job.ended = time.monotonic()
                job.done.set()
                job.changed.notify_all()
        else:
            job.done.wait(timeout=5)

    def cancel(self, job_id: str, *, observe: bool = True) -> dict:
        if not isinstance(job_id, str) or job_id not in self._jobs:
            return self._error("Unknown job ID in this run. No process was cancelled; its previous outcome is uncertain.",
                               "UNKNOWN_JOB", uncertain=True, job_id=job_id if isinstance(job_id, str) else None)
        job = self._jobs[job_id]
        self._cancel(job)
        return self._observe(job, 0) if observe else self._result(job, 0)

    def cancel_all(self) -> None:
        for job in list(self._jobs.values()):
            self._cancel(job)

    def close(self) -> None:
        self._closed = True
        self.cancel_all()

    def __enter__(self) -> ProcessManager:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
