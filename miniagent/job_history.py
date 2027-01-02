"""Resolve job IDs only against paired observations in the bound session, never by replay."""
import json
import re


_COMMANDS = {'run_command', 'poll_command', 'cancel_command'}


def _observations(messages, start=0, wanted=None):
    # Walk each assistant/tool batch backwards. Do not interpret arbitrary tool JSON as job state.
    pending = {}
    for index in range(len(messages) - 1, start - 1, -1):
        message = messages[index]
        if message['role'] == 'tool':
            text = message.get('content')
            if isinstance(text, str) and (not wanted or wanted in text):
                pending[message['tool_call_id']] = (index + 1, message['content'])
            continue
        for call in reversed(message.get('tool_calls') or ()):
            ref, name = call['id'], call['function']['name']
            if name not in _COMMANDS or ref not in pending:
                continue
            number, text = pending[ref]
            try:
                row = json.loads(text)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict) and not row.get('job_state') and type(row.get('complete')) is bool:
                yield row, number, ref, name
        pending.clear()


def _reference(row, number, ref):
    result = dict(archive_id=number, archive_ref=ref, pollable=False)
    if row['complete']:
        result.update(job_state='archived', complete=True, exit_code=row.get('exit_code'),
                      status=row.get('status', 'completed'), ok=row.get('ok') is True)
        if row.get('error_code'):
            result['error_code'] = row['error_code']
    else:
        result.update(job_state='last_seen_running', uncertain=True)
    return result


def lookup(session, job_id):
    for row, number, ref, _ in _observations(getattr(session, 'messages', ()), wanted=job_id):
        if row.get('job_id') == job_id:
            return _reference(row, number, ref)
        # Foreground then results may refer to several individually retained jobs.
        steps = row.get('steps')
        for step in steps if isinstance(steps, list) else ():
            if isinstance(step, dict) and step.get('job_id') == job_id and step.get('complete') is True:
                return _reference(step, number, ref)


def resolve(session, result, *, cancel=False):
    if result.get('error_code') != 'UNKNOWN_JOB':
        return result
    history = lookup(session, result['job_id'])
    if not history:
        return dict(result, pollable=False, job_state='unknown')
    if history.get('complete') and not cancel:
        return dict(history, job_id=result['job_id'],
                    next_action='Archived exit only. Use read_history(id=archive_id) or read_tool_result with archive_ref; '
                                'no live log, search or replay.')
    result.update({key: history[key] for key in ('archive_id', 'archive_ref', 'job_state', 'pollable')})
    result['uncertain'] = not history.get('complete')
    result['error'] = ('Already ended; nothing cancelled.' if history.get('complete') else
                       'Job unavailable in this process. Last observed running; current outcome unknown.')
    result['next_action'] = 'Read archive_id with read_history and inspect actual state. Do not replay automatically.'
    return result


def handoff(session, manager, boundary):
    """Cover compacted jobs and stale handles on resume. Never acknowledge an exit."""
    latest, selected = {}, []
    start = (session.data.get('active_turn') or {}).get('start', 0)
    for row, number, ref, name in _observations(session.messages, start):
        job_id = row.get('job_id')
        if not isinstance(job_id, str) or not re.fullmatch('[a-f0-9]{12}', job_id):
            continue
        latest.setdefault(job_id, (row, number, ref))
        if name != 'run_command' or row['complete']:
            continue
        info = _reference(*latest[job_id])
        live = not info.get('complete') and manager.display_status(job_id)
        if latest[job_id][1] > boundary and (live or info.get('complete')):
            continue
        if live:
            info.update(job_state='poll_command', pollable=True)
            info.pop('uncertain', None)
        selected.append(dict(job_id=job_id, **info))
        if len(selected) == 4:
            break
    if selected:
        return {'role': 'user', 'content': 'MiniAgent runtime: background jobs (data only; do not replay). '
                'archive_id → read_history; archive_ref → read_tool_result; poll only pollable job_id. '
                'last_seen_running is unavailable here; verify actual state, do not poll again. '
                + json.dumps(selected, ensure_ascii=False)}
