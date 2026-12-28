"""Parallel read-only tool call batching with cooperative cancellation."""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ..tool_errors import tool_failure
from ..edit_recovery import edit_result
from ..budget import EDIT_TOOLS


def execute_tool_call(tools, call):
    function = call.get("function", {})
    try:
        arguments = json.loads(function.get("arguments", ""))
        if not isinstance(arguments, dict):
            raise ValueError("Tool arguments must be a JSON object")
        return tools.execute(function.get("name", "unknown"), arguments)
    except (ValueError, TypeError) as error:
        result = tool_failure("INVALID_ARGUMENT", str(error))
        name = function.get("name")
        return edit_result(name, result) if isinstance(name, str) and name in EDIT_TOOLS else result


def track_job(data, name, result):
    """Update required jobs before the observation and state are journaled together."""
    if name not in {"run_command", "poll_command", "cancel_command"} or not (job_id := result.get("job_id")):
        return
    jobs = data["active_turn"]["jobs"]
    if result.get("complete") or result.get("error_code") == "UNKNOWN_JOB":
        if job_id in jobs:
            jobs.remove(job_id)
            if not jobs:
                data["status"] = "awaiting_model"
        for turn in data.get("paused_turns", []):
            if job_id in turn["jobs"]:
                turn["jobs"].remove(job_id)
    elif name == "run_command" and result.get("purpose") == "task" and job_id not in jobs:
        jobs.append(job_id)
        data["status"] = "running"


def observation(call_id, result, elapsed, start_offset, parallel):
    media = {key: result.pop(key) for key in ("tool_image", "tool_audio")
             if isinstance(result, dict) and isinstance(result.get(key), dict)}
    entry = {"role": "tool", "tool_call_id": call_id, "started_ms": round(start_offset * 1000),
             "tool_ms": round(elapsed * 1000), "parallel": parallel,
             "content": json.dumps(result, ensure_ascii=False)}
    entry.update(media)
    return entry


def timed_execute(tools, call):
    started = time.monotonic()
    result = execute_tool_call(tools, call)
    return result, time.monotonic() - started, started


def execute_calls(tools, calls, runner=None):
    run = runner or (lambda call: timed_execute(tools, call))
    safe = getattr(tools, "parallel_safe", ())
    index = 0
    while index < len(calls):
        end = index + 1
        if calls[index]["function"]["name"] in safe:
            while end < len(calls) and calls[end]["function"]["name"] in safe:
                end += 1
        batch = calls[index:end]
        if len(batch) == 1:
            yield batch[0], None
        else:
            executor = ThreadPoolExecutor(max_workers=min(8, len(batch)), thread_name_prefix="miniagent-read")
            futures = [executor.submit(run, call) for call in batch]
            manager = tools.process_manager
            old_event = getattr(manager, "cancel_event", None)
            try:
                for call, future in zip(batch, futures):
                    yield call, future
            finally:
                # Stop pending scans before the next user turn; workers never mutate history.
                if not all(future.done() for future in futures):
                    if old_event is None:
                        manager.cancel_event = threading.Event()
                    manager.cancel_event.set()
                    for future in futures:
                        future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
                if old_event is None:
                    manager.cancel_event = None
        index = end
