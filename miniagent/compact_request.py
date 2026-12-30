"""Plan one inert text handoff, with the isolated function protocol as a fallback."""
import json

from . import performance
from .capabilities import TextCompactRejected
from .compaction import (CompactionError, GuidanceTooLong, compact_payload, parse_strategy,
                         prompt, timed_request, guided_index, guidance, history_stats)
from .budget import estimate_tokens, usage_counts
from .messages import classify


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise CompactionError('压缩 JSON 字段重复')
    return obj


def _invalid_number(_value):
    raise CompactionError('压缩 JSON 数字无效')


def text_strategy(response):
    choice = response['choices'][0]
    message = classify(choice['message'], choice.get('end_turn'))
    if (choice.get('finish_reason', 'stop') != 'stop' or choice.get('end_turn') is False
            or message.get('phase') == 'commentary' or message.get('tool_calls')
            or message.get('refusal') or message.get('native_search')):
        raise CompactionError('压缩未返回独立的最终正文')
    result = json.loads(message.get('content') or '', object_pairs_hook=_unique_object, parse_constant=_invalid_number)
    if (not isinstance(result, dict) or result.keys() - {'summary', 'keep', 'compress_users', 'user_states'}
            or not isinstance(result.get('summary'), str) or not result['summary'].strip()
            or not isinstance(result.get('keep'), list) or not isinstance(result.get('compress_users'), list)
            or not isinstance(result.get('user_states', {}), dict)):
        raise CompactionError('压缩 JSON 字段不完整')
    result['summary'].encode('utf-8')  # Reject escaped lone surrogates before persistence.
    return result['summary'].strip(), result['compress_users'], result['keep'], result.get('user_states')


def _send(agent, report, started, prefix, tail, *, text):
    b = agent.compaction_budgets
    log = report.diagnostics
    log['protocol'] = 'json' if text else 'function'
    request, tools = compact_payload(agent, report, prefix, prompt(b, text=text) + tail, text=text)
    agent.ui.check_cancelled()
    response = timed_request(agent.ui, report, started, lambda: performance.complete(
        agent.session, agent.client, 'compact' if text else 'compact_tool', request,
        tools=tools, stream=text, compaction_limit=b.output, report=report, metrics={'estimate': log['guard_estimate']}))
    usage = response.get('usage') or {}
    log['usage'] = usage_counts(usage)
    if actual := log['usage']['prompt']:
        log['estimate_ratio'] = round(actual / log['request_estimate'], 4)
    agent.session.record_usage(usage, compact=True, manual=report.manual)
    agent.ui.compaction(report, usage=usage)
    return response


def compact_request(agent, report, started, prefix, state):
    refs, sizes, history, stale = state
    b, session = agent.compaction_budgets, agent.session
    raw = session.messages
    report.diagnostics.update({'messages': len(refs), **({'stale_reads': len(stale)} if stale else {})})
    overview = history.describe(report.diagnostics)
    agent.ui.compaction(report, stats=history_stats(raw, sizes), review=history.review, states=history.states.copy())
    rows, details = [], {} if agent.ui.editor is not None else None
    extra = guidance(report.instructions)
    index = guided_index(b, extra, raw, refs, display=rows, sizes=sizes, details=details, users=history, stale=stale)
    report.diagnostics['index_tokens'] = estimate_tokens(index)
    agent.ui.compaction(report, index=session.redact.value(rows), index_tokens=report.diagnostics['index_tokens'],
                        details={i: session.redact(text) for i, text in (details or {}).items()})
    return request_strategy(agent, report, started, prefix, extra + overview + index), index


def request_strategy(agent, report, started, prefix, tail):
    log = report.diagnostics
    if agent.tools.schemas:
        try:
            response = _send(agent, report, started, prefix, tail, text=True)
        except (TextCompactRejected, CompactionError, GuidanceTooLong) as error:
            log['json_fallback'] = type(error).__name__
        else:
            try:
                return text_strategy(response)
            except (ValueError, TypeError, RecursionError):
                log['json_fallback'] = 'invalid_response'
                log['json_usage'] = log.pop('usage')
        # Only a rejected option, local window check, or a completed but unusable
        # response permits switching protocol. Transport retries keep the same payload.
        if rows := log.get('requests'):
            rows[-1]['fallback_count'] += 1
        log['json_estimate'] = log.pop('request_estimate', None)
        log.pop('estimate_ratio', None)
    response = _send(agent, report, started, prefix, tail, text=False)
    return parse_strategy(response, log)
