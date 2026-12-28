"""One isolated Python regex interpreter per search, with bounded replies."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

if __package__:
    from ..tool_errors import ToolError


def _matches(pattern, content, skip, limit):
    hits = []
    skipped = 0
    for number, line in enumerate(content.splitlines(), 1):
        match = pattern.search(line)
        if not match:
            continue
        if skipped < skip:
            skipped += 1
            continue
        hits.append((number, match.start()))
        if len(hits) == limit:
            break
    return skipped, hits


def _serve():
    source, sensitive = json.loads(sys.stdin.buffer.readline())
    try:
        pattern = re.compile(source, 0 if sensitive else re.IGNORECASE)
    except (re.error, OverflowError, RecursionError, ValueError) as exc:
        print(json.dumps(str(exc)), flush=True)
        return
    print("null", flush=True)
    for request in sys.stdin.buffer:
        print(json.dumps(_matches(pattern, *json.loads(request))), flush=True)


FILE_SECONDS = 1.0
TOTAL_SECONDS = 10.0
POLL_SECONDS = 0.05


def _exchange(process, request):
    process.stdin.write(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())


class RegexWorker:
    def __init__(self, process, executor, cancel):
        self.process = process
        self.executor = executor
        self.cancel = cancel
        self.deadline = time.monotonic() + TOTAL_SECONDS

    def check(self):
        self.cancel()
        if time.monotonic() >= self.deadline:
            raise ToolError("Regex search exceeded its total time limit.", "REGEX_TIMEOUT")

    def request(self, *args, file=False):
        self.check()
        deadline = time.monotonic() + FILE_SECONDS if file else self.deadline
        # Poll both pipe writes and reads so a stuck child cannot block cancellation.
        future = self.executor.submit(_exchange, self.process, args)
        while True:
            self.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ToolError("Regex matching exceeded the file time limit.", "REGEX_TIMEOUT")
            try:
                result = future.result(timeout=min(POLL_SECONDS, remaining))
            except FutureTimeout:
                continue
            except (OSError, ValueError) as exc:
                raise ToolError("Regex worker did not respond correctly.", "REGEX_WORKER_FAILED") from exc
            self.check()
            if time.monotonic() >= deadline:
                raise ToolError("Regex matching exceeded the file time limit.", "REGEX_TIMEOUT")
            return result


@contextmanager
def regex_worker(source, sensitive, cancel):
    command = [sys.executable, "-I", "-S", "-X", "utf8", str(Path(__file__).resolve())]
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env)
    except OSError as exc:
        raise ToolError("Cannot start regex worker.", "REGEX_WORKER_FAILED") from exc
    with process, ThreadPoolExecutor(max_workers=1) as executor:
        try:
            worker = RegexWorker(process, executor, cancel)
            error = worker.request(source, sensitive)
            if error is not None:
                raise ToolError(error, "INVALID_REGEX")
            yield worker
            worker.check()
        finally:
            # Stop the child before joining the thread, even on Ctrl+C or timeout.
            process.kill()
            process.wait()


if __name__ == "__main__":
    _serve()
