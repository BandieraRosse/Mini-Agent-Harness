"""Local diagnostics. Do not retain arguments, tool output or arbitrary archive labels."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

from . import capabilities, chat, responses
from .budget import ALL_EDIT_TOOLS, LEGACY_EDIT_TOOLS, estimate_tokens, history_tokens, tool_statistics
from .rag import CORPUS_TOOLS
from .sessions import read_checkpoint
from .tool_errors import NEXT_ACTIONS
from .tool_metrics import ToolMetrics, metrics_report
from .tools.registry import SCHEMAS

_NAMES = {s['function']['name'] for s in SCHEMAS} | LEGACY_EDIT_TOOLS | CORPUS_TOOLS
_PYTHON = re.compile(r'(?:^|[;&|\n])\s*(?:[\w./~-]+/)?python(?:3(?:\.\d+)?)?\s+(?:(?:-[IBuES]+)\s+)*(?=-c\s|(?:-\s*)?<<)')
_PROTOCOL = {'custom_tool_call': 'Grammar', 'function_call': 'JSON'}


def _object(text):
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _requests(message, calls, rows):
    formats = {i['call_id']: _PROTOCOL[i['type']] for i in message.get('responses_items', ())
               if i.get('type') in _PROTOCOL}
    batch = message.get('tool_calls', ())
    model_calls = 0
    for item in batch:
        key = item['id']
        call = calls[key]
        name = call['name']
        args = _object(item['function']['arguments'])
        call['params'] = args
        if name == 'poll_command' and key.startswith('runtime_'):
            rows['total']['auto'] += 1
        else:
            model_calls += 1
        if name in ALL_EDIT_TOOLS:
            group = rows[formats.get(key, '协议未知')]
            group[call['outcome']] += 1
        if name == 'run_command' and isinstance(args.get('command'), str) and _PYTHON.search(args['command']):
            rows['total']['inline'] += 1
    if model_calls > 1:
        rows['total']['batch'] += model_calls
    return model_calls


def _legacy_page_reason(name, args, result):
    # Only infer requested pages where the archived offsets prove the limit was reached.
    if not result.get('truncated') or result.get('cut_reason') or result.get('next_column'):
        return
    if name not in ('read_file', 'search_text', 'find_files', 'list_directory'):
        return
    if result.get('scan_truncated'):
        result['cut_reason'] = 'scan'
        return
    start = args.get('offset', 1 if name == 'read_file' else 0)
    limit = args.get('limit')
    if type(start) is int and type(limit) is int and limit > 0 and result.get('next_offset') == start + limit:
        result['cut_reason'] = 'requested_lines' if name == 'read_file' else 'requested_limit'


def _passive_cut(result):
    return result.get('truncated') is True and result.get('cut_reason') not in ('requested_lines', 'requested_limit')


def _compare(call, key, result, recent, row):
    args = call['params']
    signature = json.dumps(args, sort_keys=True)
    row['same_args'] += signature in recent['args']
    recent['args'].add(signature)
    if call.get('repeat'):
        row['repeat'] += 1
        row['repeat_cut'] += _passive_cut(result)
    if call['name'] != 'read_file' or args.get('column') or result.get('next_column'):
        return
    start = args.get('offset', 1)
    stop = result.get('next_offset')
    if type(start) is not int or type(stop) is not int or stop <= start:
        return
    previous = recent.get(key)
    if previous:
        a, b = previous
        row['overlap'] += min(stop, b) - max(start, a) >= .8 * (stop - start)
    recent[key] = start, stop


def _observe(message, call, rows, recent, metrics):
    name = call['name']
    row = rows[name if name in _NAMES else '其他工具']
    result = _object(message['content'])
    _legacy_page_reason(name, call['params'], result)
    metrics.observe(message, call, result)
    if call['outcome'] == 'failed':
        code = result.get('error_code')
        rows['errors'][code if isinstance(code, str) and code in NEXT_ACTIONS else '未知'] += 1
    if type(result.get('truncated')) is bool:
        row['cut_known'] += 1
        row['cut'] += _passive_cut(result)
    if type(message.get('tool_ms')) is int:
        row['timed'] += 1
        row['ms'] += message['tool_ms']
    if type(message.get('parallel')) is bool:
        rows['total']['scheduled'] += 1
        rows['total']['parallel'] += message['parallel']
    if name in recent and call['outcome'] == 'ok':
        _compare(call, ('file', result.get('path')), result, recent[name], row)


def _native(message, row):
    trace = message.get("native_search")
    if not trace:
        if any(n.startswith("模型调用了厂商自带搜索") for n in message.get("search_notes", ())):
            row["legacy"] += 1
        return
    from .native_search import validate
    validate(trace)
    actions = trace["actions"]
    if actions and "source_request" in trace:
        row[trace["source_request"]] += 1
    row["responses"] += int(bool(actions or trace["unlinked"] or trace["truncated"]))
    row["unlinked"] += trace["unlinked"]
    row["cut"] += int(trace["truncated"]) + int(trace["citations_count"] > len(trace["citations"]))
    row["citations"] += trace["citations_count"]
    row["sources"] += len({s["url"] for a in actions for s in a["sources"]})
    for a in actions:
        row["actions"] += 1
        row[a["action"] if a["action"] != "unknown" else "unknown_kind"] += 1
        row[a["status"]] += 1
        row[a["action"], a["status"]] += 1
        row["terms"] += len(a["queries"])
        row[a["sources_state"]] += 1
        row["cut"] += int(a["sources_truncated"] or a["queries_truncated"])
        if a["observed_ms"] is not None:
            row["timed"] += 1
            row["ms"] += a["observed_ms"]


def _native_report(r):
    if not r or os.getenv("MINIAGENT_SEARCH_STATS") == "0":
        return
    elapsed = f"{r['ms']/r['timed']:.1f}ms" if r["timed"] else "未知"
    yield (f"厂商搜索 · 结构化响应 {r['responses']} · 旧摘要 {r['legacy']} · 未关联响应 {r['unlinked']} · "
           f"动作 {r['actions']} · 查询 {r['search']} · 可见词条 {r['terms']}")
    for kind in ("search", "open_page", "find_in_page", "unknown"):
        if r[kind if kind != "unknown" else "unknown_kind"]:
            yield (f"  {kind} · 完成 {r[kind, 'completed']} · 失败 {r[kind, 'failed']} · 未知 {r[kind, 'unknown']}")
    yield (f"  来源扩展（含动作响应） · 已请求 {r['requested']} · 未请求 {r['disabled']} · 不支持 {r['unsupported']}")
    yield (f"  来源有值 {r['present']} · 空列表 {r['empty']} · 未观察 {r['not_observed']} · 解析异常 {r['invalid']}"
           f" · 响应内去重可见来源 {r['sources']} · 响应内去重回答引用 {r['citations']} · 截断标记 {r['cut']}")
    yield (f"  平均客户端观察耗时 {elapsed} (n={r['timed']}/{r['actions']}) · 独立 token 和费用不可用")


def _cache_metrics(message_usage, total):
    if not isinstance(message_usage, dict):
        return
    rows = []
    for key, value in message_usage.items():
        if isinstance(value, dict) and str(key).isdigit():
            rows.append((int(key), value))
    rows.sort(key=lambda pair: pair[0])
    prev_prompt = prev_cached = 0
    for _, counts in rows:
        prompt = counts.get("prompt")
        cached = counts.get("cached")
        if type(prompt) is int and prompt > 0 and type(cached) is int and cached >= 0:
            total["cache_prompt"] += prompt
            total["cache_hit"] += cached
            if prev_cached > 10_000 and cached < prev_cached * 0.5 and prompt >= prev_prompt * 0.8:
                total["cache_drops"] += 1
            prev_prompt, prev_cached = prompt, cached


def _is_single_command(message):
    calls = message.get("tool_calls") or ()
    return len(calls) == 1 and calls[0].get("function", {}).get("name") == "run_command"


def summarize(data):
    messages = data['messages']
    calls = tool_statistics(messages)
    rows = defaultdict(Counter)
    total = rows['total']
    total['sessions'] = 1
    turns = data.get('turn_usage', {})
    total['turns'] = len(turns)
    total['requests'] = sum(t['requests'] for t in turns.values())
    _cache_metrics(data.get('message_usage'), total)
    recent = {name: {'args': set()} for name in ('read_file', 'search_text')}
    in_turn = False
    cmd_streak = 0
    metrics = ToolMetrics(rows, data)
    for index, m in enumerate(messages):
        metrics.advance(index, m)
        if str(index) in turns:
            in_turn = True
        if m['role'] == 'tool':
            _observe(m, calls[m['tool_call_id']], rows, recent, metrics)
        else:
            if m["role"] == "assistant":
                if "native_search" in m or "search_notes" in m:
                    _native(m, rows["native"])
                cmd_streak = cmd_streak + 1 if _is_single_command(m) else 0
                if cmd_streak >= 3:
                    total['micro_cmd_turns'] += 1
                total['max_cmd_streak'] = max(total['max_cmd_streak'], cmd_streak)
            elif m["role"] == "user":
                cmd_streak = 0
            total['text'] += history_tokens(m)
            count = _requests(m, calls, rows)
            if in_turn:
                total['tracked_calls'] += count
    for call in calls.values():
        name = call['name']
        row = rows[name if name in _NAMES else '其他工具']
        row[call['outcome']] += 1
        row['result'] += call['result']
        total['calls'] += 1
        total['result'] += call['result']
    return rows


def history(session, days=None):
    since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    rows = defaultdict(Counter)
    for path in session.directory.glob('*.json'):
        try:
            data = read_checkpoint(path)
            if data['id'] != path.stem or Path(data['workspace']) != session.workspace:
                raise ValueError('Invalid session')
            if since and datetime.fromisoformat(data['updated_at']) < since:
                continue
            part = summarize(data)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError, OverflowError):
            rows['total']['skipped'] += 1
            continue
        for key, counts in part.items():
            if key == 'total':
                peak = counts.pop('max_cmd_streak', 0)
                rows['total']['max_cmd_streak'] = max(rows['total']['max_cmd_streak'], peak)
            rows[key].update(counts)
    return rows


def _rate(count, n):
    return f'{count}/{n} ({count/n:.1%})' if n else '未知'


def _count(row):
    return row['ok'] + row['failed'] + row['unknown']


def report(rows):
    t = rows['total']
    yield f"会话 {t['sessions']} · 跳过 {t['skipped']} · 调用 {t['calls']}（自动轮询 {t['auto']}）"
    yield from _native_report(rows.get("native"))
    yield from metrics_report(rows)
    for name, row in sorted(rows.items(), key=lambda pair: -_count(pair[1])):
        if name == "native" or not _count(row):
            continue
        elapsed = f"{row['ms']/row['timed']:.1f}ms (n={row['timed']})" if row['timed'] else '未知'
        success = _rate(row['ok'], row['ok'] + row['failed'])
        line = f"{name} · {_count(row)} 次 · 成功 {success} · 未知 {row['unknown']}"
        if name in _NAMES or name == '其他工具':
            line += f" · 平均 {elapsed} · 结果 ≈{row['result']:,} · 截断（含原因未知）{_rate(row['cut'], row['cut_known'])}"
        yield line
        if name in ('read_file', 'search_text'):
            yield (f"  同参 {row['same_args']} · 相同结果 {_rate(row['repeat'], row['ok'])}"
                   f" · 重复截断 {row['repeat_cut']}" + (f" · 高重叠 {row['overlap']}" if name == 'read_file' else ''))
    if rows['errors']:
        yield '失败分类：' + ' · '.join(f'{k} {v}' for k, v in rows['errors'].most_common())
    yield f"同批 {_rate(t['batch'], t['calls']-t['auto'])} · 并行调度 {_rate(t['parallel'], t['scheduled'])}"
    yield f"内联 Python 候选 {_rate(t['inline'], _count(rows['run_command']))}"
    if t['cache_prompt']:
        yield f"缓存命中 {_rate(t['cache_hit'], t['cache_prompt'])} · 中途缓存骤降 {t['cache_drops']} 次"
    if t['max_cmd_streak'] >= 3:
        yield f"连续单条命令往返 · 最长 {t['max_cmd_streak']} 轮 · 连续≥3轮段内 {t['micro_cmd_turns']} 次"
    yield f"结果占归档正文估算 token {_rate(t['result'], t['text']+t['result'])}"
    if t['turns']:
        yield (f"每任务（有记录 n={t['turns']}）请求 {t['requests']/t['turns']:.2f} · "
               f"模型工具调用 {t['tracked_calls']/t['turns']:.2f}")
    else:
        yield '每任务请求和调用 未知'


def budget(agent):
    messages = agent.request_messages(active=[], fit=False)
    schemas = agent.tools.schemas
    config = capabilities.route(agent.client.config, messages, schemas, agent.client.ask_mode())
    disabled = getattr(agent.client, 'disabled', ())
    if config.uses_responses:
        payload = responses.payload(config, messages, schemas, True, allow_grammar='grammar' not in disabled)
    else:
        payload = chat.payload(config, messages, schemas, True)
    capabilities.adapt(payload, set(disabled) & {'summary'})
    tools = payload.pop('tools', [])
    yield f'估算 token · 工具 {estimate_tokens(tools):,} · 其余固定请求 {estimate_tokens(payload):,}'
    for tool in sorted(tools, key=estimate_tokens, reverse=True):
        spec = tool.get('function', tool)
        yield f"{spec.get('name', tool['type'])}  {estimate_tokens(tool):,}"
