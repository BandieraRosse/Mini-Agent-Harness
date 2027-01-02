"""One retained job, including the process tree and shared deadline for sequential checks."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import threading
import time

from .windows_job import _WindowsJob


def command_timeout(purpose: str, timeout: float | None) -> float:
    if timeout is not None:
        return timeout
    return 86400 if purpose in ("service", "launch") else 600


class _Job:
    def __init__(self, job_id: str, process: subprocess.Popen, cwd: Path,
                 timeout: float, windows_job: _WindowsJob | None) -> None:
        self.job_id = job_id
        self.process = process
        self.cwd = cwd
        self.timeout = timeout
        self.windows_job = windows_job
        self.elevated = False
        self.started = time.monotonic()
        self.last_output = self.started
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
        self.cancelled_by_user = False
        self.steps: list[dict] = []
        self.step_count = 0
        self.first_failure = None
        self.start_error = None
        self.capture_error: str | None = None
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.kill_lock = threading.Lock()
        self.done = threading.Event()
        self.reader: threading.Thread | None = None
        self.monitor: threading.Thread | None = None

    def exit_code(self):
        if not self.done.is_set() or self.start_error:
            return None
        return self.first_failure or self.process.returncode

    def begin_step(self):
        self.steps.append(dict(offset=self.total_bytes, complete=False, status='running'))

    def end_step(self, started):
        code = None if self.start_error else self.process.returncode
        ok = not (self.reason or self.capture_error or self.start_error) and code == 0
        status = 'stopped' if self.start_error else self.reason or 'completed'
        self.steps[-1].update(complete=True, ok=ok, exit_code=code, next_offset=self.total_bytes,
                              status=status, elapsed=round(time.monotonic() - started, 3))
        if code and self.first_failure is None:
            self.first_failure = code

    def ok(self):
        return not (self.capture_error or self.start_error or self.first_failure or self.reason or self.exit_code())

    def stop_tree(self) -> None:
        with self.kill_lock:
            if self.windows_job is not None:
                self.windows_job.stop()
            elif self.elevated:
                # Let sudo relay TERM to the root-side timeout/command group.
                self.process.terminate()
            else:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def extend(self, total_timeout):
        with self.lock:
            if self.elevated or self.purpose != 'task':
                return 'Only non-elevated tasks support extending the deadline.'
            if self.done.is_set() or self.reason or time.monotonic() >= self.started + self.timeout:
                return 'Task ended or deadline passed. Poll its outcome without total_timeout.'
            if type(total_timeout) not in (int, float) or not self.timeout < total_timeout <= 86400:
                return 'total_timeout must increase the total runtime limit, up to 86400 seconds.'
            self.timeout = total_timeout
            return None

    def _wait_deadline(self):
        while True:
            deadline = self.started + self.timeout
            try:
                self.process.wait(timeout=max(0.001, deadline - time.monotonic()))
                return
            except subprocess.TimeoutExpired:
                with self.lock:
                    if self.started + self.timeout > deadline and self.reason is None:
                        continue
                    self.reason = self.reason or 'timed_out'
                    return

    def wait_step(self):
        try:
            self._wait_deadline()
        finally:
            # Descendants may hold stdout even after the shell exits.
            self.finish_step()

    def finish_step(self):
        self.stop_tree()
        self.process.wait()
        self.reader.join(timeout=3)
        if self.reader.is_alive():
            self.capture_error = 'Output reader did not finish.'

    def monitor_failed(self, message, started):
        if self.process.poll() is None:
            self.finish_step()
        with self.lock:
            self.start_error = message
            self.reason = 'stopped'
            if self.steps and not self.steps[-1]['complete']:
                self.end_step(started)

    def cancel(self, *, by_user=False) -> None:
        with self.lock:
            if self.done.is_set():
                return
            if self.reason is None:
                self.reason = "cancelled"
                self.cancelled_by_user = by_user
        self.stop_tree()
        self.process.wait()
        # No monitor exists if thread creation failed during startup.
        if self.monitor is None or self.monitor.ident is None:
            if self.reader is not None and self.reader.ident is not None:
                self.reader.join(timeout=3)
            elif self.process.stdout:
                self.process.stdout.close()
            with self.lock:
                self.ended = time.monotonic()
                self.done.set()
                self.changed.notify_all()
        else:
            self.done.wait(timeout=5)
