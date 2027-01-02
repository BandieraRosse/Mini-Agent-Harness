"""Derived archive metrics. Only bounded categories and counts leave this session."""
import re

from .budget import COMMAND_TOOLS


_CUT_REASONS = {'requested_lines', 'default_lines', 'chars', 'tokens', 'scan', 'output_budget', 'requested_limit', 'default_limit'}
_JOB_FAILURES = {'COMMAND_CANCELLED': 'cancelled', 'COMMAND_TIMEOUT': 'timeout',
                 'COMMAND_FAILED': 'nonzero', 'OUTPUT_CAPTURE_FAILED': 'capture'}


def _versions(data):
    versions = {}
    epochs = data.get('runtime_epochs')
    for epoch in epochs if isinstance(epochs, list) else ():
        if not isinstance(epoch, dict) or type(epoch.get('start')) is not int:
            continue
        version = epoch.get('agent_version')
        valid = isinstance(version, str) and re.fullmatch(r'[0-9]{1,4}(?:\.[0-9]{1,4}){2}', version)
        versions[epoch['start']] = version if valid else '未知'
    return versions


def _cut(row, result):
    if not result.get('truncated'):
        return
    reason = result.get('cut_reason')
    row[reason if isinstance(reason, str) and reason in _CUT_REASONS else 'unclassified'] += 1
    row['fragment'] += bool(result.get('next_column'))


def _search(rows, result, message):
    engine = result.get('provider')
    row = rows['search:' + (engine if engine in ('google', 'bing', 'exa') else 'unknown')]
    row['calls'] += 1
    row['errors'] += result.get('ok') is False
    row['summaries'] += bool(result.get('summary'))
    row['sources'] += bool(result.get('results'))
    quality = result.get('quality')
    if quality in ('good', 'low', 'irrelevant', 'empty'):
        row[quality] += 1
    else:
        row['unrated'] += 1
    elapsed = result.get('provider_ms', message.get('tool_ms'))
    if type(elapsed) is int and elapsed >= 0:
        row['ms'] += elapsed
        row['timed'] += 1
    # Older Google rows counted generated search phrases, not requests.
    if all(type(result.get(k)) is int and result[k] >= 0 for k in ('request_count', 'query_count')):
        row['requests'] += result['request_count']
        row['queries'] += result['query_count']
        row['measured'] += 1


class ToolMetrics:
    def __init__(self, rows, data):
        self.rows = rows
        self.epochs = _versions(data)
        self.version = '未知'
        self.jobs = {}
        self.output_sizes = {}
        self.pending = {}

    def advance(self, index, message):
        if index in self.epochs:
            self.version = self.epochs[index]
            # A resumed turn gets a new monotonic clock origin.
            self.pending = dict.fromkeys(self.pending)
        if message['role'] == 'user' and not str(message.get('content')).startswith('MiniAgent runtime:'):
            self.pending.clear()

    def _command(self, name, result):
        if result.get('job_state'):
            return  # Archive references are not new observations.
        self._poll_progress(name, result)
        steps = result.get('steps')
        # Foreground steps own separate jobs; background steps share the parent.
        jobs = [s for s in steps if isinstance(s, dict) and s.get('job_id')] if isinstance(steps, list) else []
        for item in jobs or [result]:
            self._job(name, item)

    def _poll_progress(self, name, result):
        key, size = result.get('job_id'), result.get('total_bytes')
        if not isinstance(key, str) or type(size) is not int:
            return
        previous = self.output_sizes.get(key)
        self.output_sizes[key] = size
        if name == 'poll_command' and result.get('complete') is False and previous is not None:
            row = self.rows['poll_progress']
            row['running'] += 1
            if previous == size:
                row['unchanged'] += 1
                row['empty'] += not (result.get('output') or result.get('output_tail'))

    def _job(self, name, result):
        key = result.get('job_id')
        if not isinstance(key, str) or not key:
            return
        row = self.rows['jobs']
        if name == 'run_command' and key not in self.jobs:
            self.jobs[key] = 'pending'
            row['started'] += 1
            row['pending'] += 1
        if result.get('complete') is not True or key not in self.jobs or type(result.get('ok')) is not bool:
            return
        if self.jobs[key] != 'pending':
            row['repeat_terminal'] += 1
            return
        category = 'passed' if result.get('ok') else _JOB_FAILURES.get(result.get('error_code'), 'other')
        self.jobs[key] = category
        row['pending'] -= 1
        row[category] += 1

    def _edit(self, name, args, result, message):
        path = args.get('path')
        if not isinstance(path, str):
            return
        row = self.rows['recovery']
        start = message.get('started_ms')
        if name == 'read_file' and path in self.pending:
            row['rereads'] += 1
        elif name == 'edit_file' and result.get('error_code') == 'EDIT_CONFLICT':
            row['conflicts'] += 1
            if path not in self.pending:
                row['episodes'] += 1
                self.pending[path] = start
            else:
                row['repeated'] += 1
        elif name in ('edit_file', 'write_file') and result.get('ok') and result.get('changed', True) and path in self.pending:
            before = self.pending.pop(path)
            row['resolved'] += 1
            row['reuse'] += bool(args.get('reuse'))
            if type(start) is int and type(before) is int and start >= before:
                row['timed'] += 1
                row['ms'] += start - before

    def observe(self, message, call, result):
        name = call['name']
        if name in COMMAND_TOOLS:
            self._command(name, result)
        elif name == 'web_search':
            if isinstance(prior := result.get('prior_search'), dict):
                _search(self.rows, prior, {})
            _search(self.rows, result, message)
        elif name in ('read_file', 'edit_file', 'write_file'):
            self._edit(name, call['params'], result, message)
        if name in ('read_file', 'search_text', 'find_files', 'list_directory'):
            _cut(self.rows['paging'], result)
        version = self.rows['version:' + self.version]
        version['calls'] += 1
        version['errors'] += call['outcome'] == 'failed'
        version['uncertain'] += call['outcome'] == 'unknown'


def metrics_report(rows):
    if r := rows.get('jobs'):
        yield (f"命令任务 · 启动 {r['started']} · 成功 {r['passed']} · 非零 {r['nonzero']} · 超时 {r['timeout']}"
               f" · 取消 {r['cancelled']} · 其他失败 {r['capture'] + r['other']} · 未见终态 {r['pending']}"
               f" · 重复查看终态 {r['repeat_terminal']}")
    if r := rows.get('poll_progress'):
        yield f"运行中轮询（可比较） {r['running']} · 日志未增长 {r['unchanged']} · 其中空返回 {r['empty']}"
    if r := rows.get('recovery'):
        delay = f"{r['ms']/r['timed']/1000:.1f}s" if r['timed'] else '未知'
        yield (f"编辑冲突 {r['conflicts']} · 同轮同路径后续成功 {r['resolved']}/{r['episodes']}"
               f" · 再次冲突 {r['repeated']} · 补读 {r['rereads']} · 复用 {r['reuse']} · 平均重试间隔 {delay}")
    if r := rows.get('paging'):
        yield (f"文件分页 · 指定行/条数 {r['requested_lines'] + r['requested_limit']}"
               f" · 默认行/条数 {r['default_lines'] + r['default_limit']} · token {r['tokens']} · 字符 {r['chars']}"
               f" · 其中行内分片 {r['fragment']} · 搜索输出预算 {r['output_budget']} · 扫描上限 {r['scan']}"
               f" · 原因未知 {r['unclassified']}")
    for key, r in sorted(rows.items()):
        if key.startswith('version:'):
            yield f"版本 {key[8:]} · 调用 {r['calls']} · 失败 {r['errors']} · 未知 {r['uncertain']}"
        elif key.startswith('search:'):
            elapsed = f"{r['ms']/r['timed']:.0f}ms" if r['timed'] else '未知'
            yield (f"检索 {key[7:]} · 调用 {r['calls']} · 失败 {r['errors']} · 平均 {elapsed} · 有摘要 {r['summaries']} · 有来源 {r['sources']}"
                   f" · good/low/irrelevant/empty {r['good']}/{r['low']}/{r['irrelevant']}/{r['empty']}"
                   f" · 未评分 {r['unrated']} · 请求/检索词 {r['requests']}/{r['queries']} (n={r['measured']})")
