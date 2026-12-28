"""Offline continuity probes against real compaction, checkpoints and model projections."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent.budget import estimate_tokens
from miniagent.core import Agent
from miniagent.sessions import Session, validate_and_repair


def filler(target, cycle):
    line = 'Reviewed branch: preserve explicit user limits and existing defaults.\n'
    block = line * 120
    size = estimate_tokens(block) + 140
    for index in range(target // size):
        call = dict(id=f'lookup_{cycle}_{index}', type='function',
                    function=dict(name='run_command', arguments='{"command":"inspect"}'))
        yield dict(role='assistant', content=f'Review {index}', tool_calls=[call])
        yield dict(role='tool', tool_call_id=call['id'], content=json.dumps(dict(ok=True, output=block)))


def batch(job_id, pending):
    call = dict(id='cmd_' + job_id, type='function', function=dict(name='run_command',
                                                                arguments='{"command":"run tests"}'))
    result = dict(ok=pending, complete=not pending, purpose='task', job_id=job_id, output='log\n' * 8000)
    if not pending:
        result['exit_code'] = 9
    return [dict(role='assistant', content=None, tool_calls=[call]),
            dict(role='tool', tool_call_id=call['id'], content=json.dumps(result))]


def compress(session, target, cycle, mode):
    client = Mock(config=SimpleNamespace(max_tokens=16384))
    agent = Agent(client, session, SimpleNamespace(schemas=[]), [], Mock(), context_tokens=256000)
    job_id = f'{cycle:012x}'
    pending = mode == 'pending'
    session.messages.append(dict(role='user', content=f'Correction {cycle}: supersede earlier targets; use limit {cycle}.'))
    session.messages.extend(batch(job_id, pending))
    current = agent.context_usage()[0]
    session.messages[-3:-3] = list(filler(target - current, cycle))
    session.data.update(status='interrupted', active_turn=dict(start=0, jobs=[job_id] if pending else []))
    args = dict(summary='' if mode == 'fallback' else 'Reviewed defaults; consult latest correction.',
                keep=[], compress_users=[])
    client.complete.return_value = {'choices': [{'message': {'tool_calls': [
        {'function': {'name': 'compact_context', 'arguments': json.dumps(args)}}]}}]}
    before = agent.context_usage()[0]
    automatic = before >= agent.compaction_threshold()
    if not agent.compact(force=not automatic) or session.data['context_failure'] != (mode == 'fallback'):
        raise ValueError((before, session.data.get('compaction_failure')))
    result = inspect_view(agent, session, cycle, pending, job_id)
    return dict(target=target, mode=mode, cycle=cycle, before=before, automatic=automatic,
                after=agent.context_usage()[0], **result)


def inspect_view(agent, session, cycle, pending, job_id):
    view = agent.request_messages()
    if validate_and_repair(session.messages) != session.messages or agent.client.complete.call_count != 1:
        raise ValueError('Unexpected history repair or repeated request')
    if session.messages[-2:] != batch(job_id, pending):
        raise ValueError('Archive modified')
    receipt = session.data['context_observation']
    if not receipt or receipt not in [m.get('content') for m in view]:
        raise ValueError('Missing receipt')
    return dict(correction=any(f'Correction {cycle}:' in (m.get('content') or '')
                               for m in view if m['role'] == 'user'),
                status='"complete": false' in receipt if pending else '"exit_code": 9' in receipt,
                job_visible=job_id in receipt if pending else None)


def scenario(target, mode):
    with TemporaryDirectory() as temp, patch.dict(os.environ, MINIAGENT_HOME=temp, LOCALAPPDATA=temp,
                                                  XDG_CONFIG_HOME=temp):
        root = Path(temp)
        session = Session(root, 'custom', 'test')
        try:
            session.messages.append(dict(role='user', content='Use default limit.'))
            for cycle in range(1, 4):
                row = compress(session, target, cycle, mode)
                before = session.active_messages()
                session.close()
                session = Session(root, 'custom', 'test').load(session.data['id'])
                row['restored'] = session.active_messages() == before and session.data['active_turn']['jobs'] == (
                    [f'{cycle:012x}'] if mode == 'pending' else [])
                yield row
        finally:
            session.close()


if __name__ == '__main__':
    for size in (50000, 150000, 250000):
        for mode in ('failed_job', 'pending', 'fallback'):
            for row in scenario(size, mode):
                print(json.dumps(row), flush=True)
                if row['job_visible'] is False or not all(row[key] for key in ('status', 'restored', 'correction')):
                    raise SystemExit('Continuity invariant failed')
