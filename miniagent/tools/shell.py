"""Bridge validated tool calls to the process manager."""
from __future__ import annotations

import time

from ..processes import SUCCESS_OUTPUT_BYTES, command_timeout
from ..tool_errors import ToolError, tool_failure
from .files import MAX_FILE_BYTES


_STEP_FIELDS = ('job_id', 'ok', 'complete', 'exit_code', 'error_code', 'status', 'elapsed',
                'truncated', 'next_offset', 'has_more')


def _step_options(commands, options):
    if not 2 <= len(commands) <= 8 or not all(isinstance(c, str) and c.strip() for c in commands):
        raise ToolError('then requires 1–7 additional nonempty command strings.')
    if sum(map(len, commands)) > MAX_FILE_BYTES:
        raise ToolError('Combined command strings exceed the command length limit.')
    if (options.get('purpose', 'task') != 'task' or options.get('background') or
            options.get('sudo') or 'yield_time_ms' in options):
        raise ToolError('Use then only for foreground tasks without sudo or yield_time_ms.')
    budget = options.get('max_output_bytes', SUCCESS_OUTPUT_BYTES) // len(commands)
    if budget < 256:
        raise ToolError('Provide at least 256 output bytes per step.')
    return {**options, 'max_output_bytes': budget}


def _step_report(results, count):
    # Never let a later success mask a failed check. Expose the live ID if a wait was interrupted.
    last = results[-1]
    primary = next((r for r in results if not r['ok']), last) if last['ok'] else last
    fields = ('ok', 'job_id', 'complete', 'status', 'purpose', 'exit_code', 'cwd', 'timeout',
              'error', 'error_code', 'next_action', 'retryable', 'denied', 'shell_hint')
    aggregate = {key: primary[key] for key in fields if key in primary}
    if last.get('complete') is False:
        aggregate.update(job_id=last['job_id'], purpose='task', complete=False, status='running', exit_code=None)
    elif 'complete' not in last:
        aggregate.update(complete=True, status='stopped')
    aggregate['steps'] = [{k: r[k] for k in _STEP_FIELDS if k in r} for r in results]
    aggregate['remaining_steps'] = count - len(results)
    aggregate['truncated'] = any(r.get('truncated') for r in results)
    aggregate['elapsed'] = round(sum(r.get('elapsed', 0) for r in results), 3)
    parts = []
    for index, result in enumerate(results, 1):
        text = result.get('output', '')
        if result.get('output_tail'):
            text += '\n[... omitted ...]\n' + result['output_tail']
        parts.append(f"[step {index}]\n{text}")
    aggregate['output'] = '\n'.join(parts)
    return aggregate


def _run_steps(manager, commands, cwd, timeout, options, continue_on_error):
    options = _step_options(commands, options)
    results = []
    deadline = time.monotonic() + timeout
    for command in commands:
        left = deadline - time.monotonic()
        if left <= 0:
            results.append(tool_failure('COMMAND_TIMEOUT', 'No time left to start the next step.', started=False))
            break
        result = manager.run(command=command, cwd=cwd, timeout=left, **options)
        results.append(result)
        if not result.get('complete') or (not result['ok'] and not (
                continue_on_error and result.get('error_code') == 'COMMAND_FAILED')):
            break
    return _step_report(results, len(commands))


class ShellTools:
    def _run_command(self, command: str, cwd: str = '.', timeout: float | None = None,
                     purpose: str = 'task', then=None, **options) -> dict:
        continue_on_error = options.pop('continue_on_error', False)
        if not command.strip():
            raise ToolError('command must not be empty.')
        resolved_cwd = str(self._path(cwd, directory=True, read_only=True))
        timeout = command_timeout(purpose, timeout)
        if then is not None:
            return _run_steps(self.process_manager, [command, *then], resolved_cwd, timeout,
                              dict(options, purpose=purpose), continue_on_error)
        if continue_on_error:
            raise ToolError('continue_on_error requires then.')
        return self.process_manager.run(command=command, cwd=resolved_cwd, timeout=timeout,
                                        purpose=purpose, **options)

    def completion_blockers(self) -> list[dict]:
        return self.process_manager.completion_blockers()

    def _poll_command(self, job_id: str, find: str | None = None, **options) -> dict:
        if find is not None:
            if 'output_mode' in options or 'wait_ms' in options or options.get('wait') not in (None, 'immediate'):
                raise ToolError('find reads immediately; omit wait and output_mode.')
            return self.process_manager.find_output(job_id, find, options.get('offset', 0), options.get('max_output_bytes'))
        return self.process_manager.poll(job_id, **options)

    def _cancel_command(self, job_id: str) -> dict:
        return self.process_manager.cancel(job_id)

    def close(self) -> None:
        self.process_manager.close()
