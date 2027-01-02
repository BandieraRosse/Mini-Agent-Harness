"""Session-local request timings. Never capture payloads, URLs, headers or exception text."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil, isfinite
from time import monotonic, time

from .budget import usage_counts
from . import retry as retry_policy

# One logical completion may span multiple HTTP attempts and protocol fallbacks.
_current = ContextVar('request_clock', default=None)
_tool_session = ContextVar('tool_session', default=None)
KINDS = {'work', 'review', 'compact', 'compact_tool', 'repair', 'shorten', 'legacy'}
FIELDS = frozenset('started_ms request_ms first_event_ms first_output_ms last_output_ms max_output_gap_ms generation_ms prepare_ms '
                   'serialize_ms retry_count retry_wait_ms fallback_count failed estimate media_tokens '
                   'overload_retries rate_limit_retries server_retries partial_retries '
                   'connect_ms send_ms headers_ms body_bytes sent_bytes received_bytes media_match calibrated '
                   'prompt completion cached reasoning'.split())


_CATEGORIES = frozenset('network timeout tls stream_eof http provider overload rate_limit server '
                        'protocol output_limit serialization cancelled superseded client'.split())
_LABELS = {
    'failure_stage': frozenset('prepare transport http stream response validate retry_wait'.split()),
    'failure_category': _CATEGORIES,
    'retry_reason': _CATEGORIES | {'stale_connection'},
    'stop_reason': frozenset('not_retryable retry_limit disabled partial_output retry_after_limit '
                             'single_attempt user_cancelled superseded client_error'.split()),
}


def _valid_field(key, value):
    if key in _LABELS:
        return type(value) is str and value in _LABELS[key]
    if key in ('received_output', 'retry_eligible'):
        return type(value) is bool
    if key == 'http_status':
        return value is None or (type(value) is int and 100 <= value <= 599)
    return key in FIELDS and (value is None or (type(value) is int and value >= 0))


def stage(name, status=None):
    if (clock := _current.get()) is not None:
        row = clock[1]
        row['failure_stage'] = name if _valid_field('failure_stage', name) else 'prepare'
        row['http_status'] = status if _valid_field('http_status', status) else None


def retrying(reason, status=None):
    if (clock := _current.get()) is not None:
        stage('retry_wait', status)
        clock[1]['retry_reason'] = reason if _valid_field('retry_reason', reason) else 'client'


def _failure(row, error):
    category = retry_policy.category(error)
    reason = getattr(error, 'stop_reason', None)
    if category in ('cancelled', 'superseded'):
        reason = 'user_cancelled' if category == 'cancelled' else 'superseded'
    if not _valid_field('stop_reason', reason):
        reason = 'client_error' if category == 'client' else 'not_retryable'
    status = getattr(error, 'status', None) or row.get('http_status')
    row.update(failure_stage=row.get('failure_stage', 'prepare'), failure_category=category,
               received_output='first_output_ms' in row or getattr(error, 'generated', False) is True,
               http_status=status if _valid_field('http_status', status) else None,
               retry_eligible=getattr(error, 'retryable', False) is True, stop_reason=reason)


def ms(start):
    return max(0, round((monotonic() - start) * 1000))


def event(*, output=False):
    if (clock := _current.get()) is None:
        return
    start, row = clock
    if 'first_event_ms' not in row:
        row['first_event_ms'] = ms(start)
    if output:
        now = ms(start)
        row.setdefault('first_output_ms', now)
        _output_gap(row, now)
        row['last_output_ms'] = now


def _output_gap(row, now):
    gap = now - row.get('last_output_ms', 0)
    row['max_output_gap_ms'] = max(row.get('max_output_gap_ms', 0), gap)


def add(key, value=1):
    if (clock := _current.get()) is not None:
        row = clock[1]
        row[key] = row.get(key, 0) + value


@contextmanager
def transport_time(key):
    start = monotonic()
    try:
        yield
    finally:
        add(key, ms(start))


def retry(service, partial):
    add('retry_count')
    if service in retry_policy.LABELS:
        add(service + '_retries')
    if partial:
        add('partial_retries')


@contextmanager
def elapsed(session, key):
    start = monotonic()
    try:
        yield
    finally:
        totals = session.data['usage']
        duration = ms(start)
        totals[key] = totals.get(key, 0) + duration
        if key == 'background_wait_ms':
            totals['longest_wait_ms'] = max(totals.get('longest_wait_ms', 0), duration)


@contextmanager
def tool_batch(session):
    # Only the dispatch thread owns session totals, never a background monitor.
    token = _tool_session.set(session)
    try:
        with elapsed(session, 'tool_wall_ms'):
            yield
    finally:
        _tool_session.reset(token)


@contextmanager
def command_time(key):
    session = _tool_session.get()
    if session is None:
        yield
        return
    with elapsed(session, key):
        yield


def complete(session, client, kind, *args, metrics=None, report=None, **kwargs):
    row = dict(kind=kind, started_ms=round(time() * 1000), retry_count=0, retry_wait_ms=0,
               fallback_count=0, failed=1, **(metrics or {}))
    start = monotonic()
    token = _current.set((start, row))
    try:
        response = client.complete(*args, **kwargs)
        row.update(usage_counts(response.get('usage')), failed=0)
        row.pop('failure_stage', None)
        row.pop('http_status', None)
        return response
    except BaseException as error:
        _failure(row, error)
        raise
    finally:
        _current.reset(token)
        row['request_ms'] = ms(start)
        if 'first_event_ms' in row:
            _output_gap(row, row['request_ms'])
        if 'first_output_ms' in row:
            row['generation_ms'] = row['request_ms'] - row['first_output_ms']
        # Group by the next archive slot, including failed/auxiliary requests without a reply.
        if report is not None:
            report.diagnostics.setdefault('requests', []).append(row)
        else:
            key = str(len(session.messages))
            session.data.setdefault('request_metrics', {}).setdefault(key, []).append(row)


def validate(data):
    groups = data.get('request_metrics', {})
    if not isinstance(groups, dict):
        raise ValueError('Invalid request metrics')
    for key, rows in groups.items():
        if (not key.isascii() or not key.isdigit() or len(key) > 9 or int(key) > len(data['messages'])
                or not isinstance(rows, list)):
            raise ValueError('Invalid request group')
        validate_rows(rows)


def validate_rows(rows):
    if not isinstance(rows, list):
        raise ValueError('Invalid requests')
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get('kind'), str) or row['kind'] not in KINDS
                or type(row.get('request_ms')) is not int
                or any(not _valid_field(k, v) for k, v in row.items() if k != 'kind')):
            raise ValueError('Invalid request metric')


def _compactions(data):
    # Reports are optional display metadata. Ignore corrupt rows, including on resume.
    reports = data.get('compact_reports')
    for item in reports if isinstance(reports, list) else ():
        try:
            duration = item['elapsed']
            rows = item['diagnostics'].get('requests', [])
            validate_rows(rows)
            if type(duration) in (int, float) and isfinite(duration) and duration >= 0:
                yield duration, rows
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
            continue


def _cache(totals):
    if any(k not in totals or totals.get(k + '_missing') for k in ('prompt', 'cached')):
        return None
    return totals['prompt'], totals['cached']


def _cache_line(pair):
    if pair is None or not 0 <= pair[1] <= pair[0] or not pair[0]:
        return '缓存率未知'
    prompt, cached = pair
    return f'输入 {prompt:,} · 缓存 {cached:,}（{cached/prompt:.2%}） · 未缓存 {prompt-cached:,}'


def _economy(totals):
    total = _cache(totals)
    compact = _cache(totals['compression']) if 'compression' in totals else (0, 0)
    work = None
    share = '未知'
    if total and compact:
        work = (total[0] - compact[0], total[1] - compact[1])
        uncached = total[0] - total[1]
        if uncached > 0 and 0 <= compact[0] - compact[1] <= uncached:
            share = f'{(compact[0]-compact[1])/uncached:.2%}'
    yield '普通（含复核） · ' + _cache_line(work)
    yield '压缩 · ' + _cache_line(compact) + ' · 占未缓存输入 ' + share
    if compact and compact[0] and not compact[1]:
        yield '提示：压缩请求未命中缓存。'


def _seconds(value):
    return '未知' if value is None else f'{value/1000:,.3f}s'


def _sum(rows, key):
    values = [r[key] for r in rows if r.get(key) is not None]
    return sum(values) if values else None


def _latency(rows, key):
    values = sorted(r[key] for r in rows if r.get(key) is not None)
    n = len(values)
    if not n:
        return '未知'
    return f'P50 {_seconds(values[(n-1)//2])} · P95 {_seconds(values[ceil(.95*n)-1])} · n={n}'


def _estimates(rows):
    measured = [r for r in rows if r.get('estimate') and r.get('prompt')]
    if measured:
        errors = [(r['estimate']-r['prompt'])/r['prompt'] for r in measured]
        last = measured[-1]
        yield (f"普通请求估算 · 最近 {last['estimate']:,} / 实际 {last['prompt']:,}（{errors[-1]:+.1%}）"
               f' · 绝对误差≥20% {sum(abs(v) >= .2 for v in errors)}/{len(errors)}')
    media = [r for r in rows if r.get('media_tokens')]
    if media:
        yield (f"多模态 · 复用实测前缀 {sum(bool(r.get('calibrated')) for r in media)}/{len(media)}"
               f" · 附件不匹配未学习 {sum(r.get('media_match') == 0 for r in media)}")


def _retry_details(rows):
    reasons = [('服务过载', 'overload'), ('限流', 'rate_limit'), ('服务异常', 'server'), ('丢弃未完成响应', 'partial')]
    details = [f'{label} {count} 次' for label, key in reasons if (count := _sum(rows, key + '_retries'))]
    if details:
        yield '重试明细（可重叠） · ' + ' · '.join(details)


def _failure_details(rows):
    failed = [r for r in rows if r.get('failed')]
    if not failed:
        return
    counts = Counter(r.get('failure_category', '未知') for r in failed)
    yield '失败分类 · ' + ' · '.join(f'{key} {value} 次' for key, value in counts.most_common())
    last = max(failed, key=lambda r: r.get('started_ms') or 0)
    if 'stop_reason' in last:
        output = '已输出' if last.get('received_output') else '未输出'
        yield (f"最近失败 · {last.get('failure_stage', '未知')} / {last.get('failure_category', '未知')}"
               f" · HTTP {last.get('http_status') or '未知'} · {output} · {last['stop_reason']}"
               f" · 重试 {last.get('retry_count', 0)} 次" + (f"（{last['retry_reason']}）" if last.get('retry_reason') else ''))


def _stream_progress(rows):
    gaps = [r['max_output_gap_ms'] for r in rows if r.get('max_output_gap_ms') is not None]
    if gaps:
        yield f'流式请求最长无输出间隔（含首尾） {_seconds(max(gaps))} · ≥120s 的请求 {sum(g >= 120000 for g in gaps)} 次'


def _stages(rows):
    for key, label in [('prepare_ms', '请求前准备'), ('request_ms', '请求全程'),
                       ('send_ms', '发送（含建连）'), ('headers_ms', '等响应头')]:
        total = _sum(rows, key)
        if total is not None:
            yield f'{label} {_seconds(total)} · {_latency(rows, key)}'


def report(data):
    usage = data.get('usage', {})
    saved = [r for group in data.get('request_metrics', {}).values() for r in group]
    work = [r for r in saved if r['kind'] in ('work', 'review')]
    compactions = list(_compactions(data))
    rows = saved + [r for _, requests in compactions for r in requests]
    yield f"会话性能 · 工作用时 {_seconds(usage.get('work_ms'))} · 仅统计已记录部分；各阶段有重叠，不可相加"
    yield from _economy(usage)
    compact_ms = round(sum(s for s, _ in compactions)*1000) if compactions else None
    yield (f"普通请求计时样本 {len(work)} 次 · {_seconds(_sum(work, 'request_ms'))} · "
           f"上下文压缩记录 {len(compactions)} 次 · {_seconds(compact_ms)}")
    yield (f"工具墙钟 {_seconds(usage.get('tool_wall_ms'))} · 后台等待 {_seconds(usage.get('background_wait_ms'))}"
           f" · 最长单次 {_seconds(usage.get('longest_wait_ms'))}")
    if 'command_check_ms' in usage:
        yield (f"命令 · 检查与审批 {_seconds(usage['command_check_ms'])}"
               f" · 创建作业 {_seconds(usage.get('command_launch_ms'))}"
               f" · 等首次返回 {_seconds(usage.get('command_wait_ms'))}")
    if not rows:
        yield '无请求计时记录，延迟未知。'
        return
    slow = max(rows, key=lambda r: r['request_ms'])
    yield (f"请求 {len(rows)} 次（失败 {_sum(rows, 'failed')}） · 最慢 {slow['kind']} {_seconds(slow['request_ms'])}"
           f" · 请求重试 {_sum(rows, 'retry_count')} 次，等待 {_seconds(_sum(rows, 'retry_wait_ms'))}"
           f" · 接口回退 {_sum(rows, 'fallback_count')} 次")
    yield from _retry_details(rows)
    yield from _failure_details(rows)
    yield '首事件 ' + _latency(rows, 'first_event_ms') + ' · 首输出 ' + _latency(rows, 'first_output_ms')
    yield from _stream_progress(rows)
    yield from _stages(rows)
    yield (f"序列化 {_seconds(_sum(rows, 'serialize_ms'))}"
           f" · 建连 {_seconds(_sum(rows, 'connect_ms'))} · 首输出至结束 {_seconds(_sum(rows, 'generation_ms'))}")
    if body := _sum(rows, 'body_bytes'):
        yield f'序列化请求正文 {body:,} B'
    for key, label in [('sent_bytes', '发送'), ('received_bytes', '接收')]:
        if key in usage:
            yield f'{label}正文 {usage[key]:,} B'
    yield from _estimates(work)
