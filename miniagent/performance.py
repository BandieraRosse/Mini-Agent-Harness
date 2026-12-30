"""Session-local request timings. Never capture payloads, URLs, headers or exception text."""
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil, isfinite
from time import monotonic, time

from .budget import usage_counts

# One logical completion may span multiple HTTP attempts and protocol fallbacks.
_current = ContextVar('request_clock', default=None)
KINDS = {'work', 'review', 'compact', 'compact_tool', 'repair', 'shorten', 'legacy'}
FIELDS = frozenset('started_ms request_ms first_event_ms first_output_ms generation_ms prepare_ms '
                   'serialize_ms retry_count retry_wait_ms fallback_count failed estimate media_tokens '
                   'overload_retries rate_limit_retries server_retries partial_retries '
                   'connect_ms body_bytes sent_bytes received_bytes media_match calibrated '
                   'prompt completion cached reasoning'.split())


def ms(start):
    return max(0, round((monotonic() - start) * 1000))


def event(*, output=False):
    if (clock := _current.get()) is None:
        return
    start, row = clock
    if 'first_event_ms' not in row:
        row['first_event_ms'] = ms(start)
    if output and 'first_output_ms' not in row:
        row['first_output_ms'] = ms(start)


def add(key, value=1):
    if (clock := _current.get()) is not None:
        row = clock[1]
        row[key] = row.get(key, 0) + value


def retry(service, partial):
    add('retry_count')
    if service:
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


def complete(session, client, kind, *args, metrics=None, report=None, **kwargs):
    row = dict(kind=kind, started_ms=round(time() * 1000), retry_count=0, retry_wait_ms=0,
               fallback_count=0, failed=1, **(metrics or {}))
    start = monotonic()
    token = _current.set((start, row))
    try:
        response = client.complete(*args, **kwargs)
        row.update(usage_counts(response.get('usage')), failed=0)
        return response
    finally:
        _current.reset(token)
        row['request_ms'] = ms(start)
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
                or any(k not in FIELDS or (v is not None and (type(v) is not int or v < 0))
                       for k, v in row.items() if k != 'kind')):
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
    if not rows:
        yield '无请求计时记录，延迟未知。'
        return
    slow = max(rows, key=lambda r: r['request_ms'])
    yield (f"请求 {len(rows)} 次（失败 {_sum(rows, 'failed')}） · 最慢 {slow['kind']} {_seconds(slow['request_ms'])}"
           f" · 请求重试 {_sum(rows, 'retry_count')} 次，等待 {_seconds(_sum(rows, 'retry_wait_ms'))}"
           f" · 接口回退 {_sum(rows, 'fallback_count')} 次")
    yield from _retry_details(rows)
    yield '首事件 ' + _latency(rows, 'first_event_ms') + ' · 首输出 ' + _latency(rows, 'first_output_ms')
    yield (f"准备 {_seconds(_sum(rows, 'prepare_ms'))} · 序列化 {_seconds(_sum(rows, 'serialize_ms'))}"
           f" · 建连 {_seconds(_sum(rows, 'connect_ms'))} · 首输出至结束 {_seconds(_sum(rows, 'generation_ms'))}")
    if body := _sum(rows, 'body_bytes'):
        yield f'序列化请求正文 {body:,} B'
    for key, label in [('sent_bytes', '发送'), ('received_bytes', '接收')]:
        if key in usage:
            yield f'{label}正文 {usage[key]:,} B'
    yield from _estimates(work)
