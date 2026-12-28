"""Display a single compression attempt without changing the model's index."""
from collections import Counter
from dataclasses import dataclass, field
import re
from typing import Callable

from .budget import usage_counts
from .compaction import Budgets, check_view, excerpt, history_rows, history_stats, message_detail
from .user_history import LABELS
from .presentation import _clip
from .tables import plain_table, table_rows


ROLES = {'U': '用户', 'A': '模型', 'T': '工具', 'S': '系统'}
REASONS = {
    'invalid ID': '编号无效或不在活跃上下文中',
    'duplicate ID': '重复编号，已忽略',
    'invalid item': '选择格式无效',
    'ineligible role': '仅可选取模型或工具消息',
    'role/threshold': '角色或保护范围不符合审查条件',
    'invalid ranges': '行号范围无效',
    'oversized keep': '较大原文超出保留预算',
    'keep budget': '指定原文超过保留预算',
    'recent budget': '为满足上下文目标，移出近期原文',
}


def reason(text):
    match = re.fullmatch(r'recent limit at archive ID (\d+) \(group (\d+) tokens\)', text)
    if match:
        return f'#{match[1]} 所属消息组约 {int(match[2]):,} tokens，超出近期原文预算'
    for key, description in REASONS.items():
        if text.startswith(key + ' '):
            item = text[len(key)+1:].replace(' at context target', '（受上下文目标限制）')
            return f'#{item} {description}'
    return text


def usage_line(usage):
    return count_line(usage_counts(usage))


def count_line(counts):
    values = {k: '未知' if v is None else f'{v:,}' for k, v in counts.items()}
    return (f'输入 {values["prompt"]}（缓存 {values["cached"]}）'
            f' · 输出 {values["completion"]}（推理 {values["reasoning"]}）')


def _ranges(ranges):
    if ranges is None:
        return '全文'
    return '、'.join(f'{a}–{b}' if a != b else str(a) for a, b in ranges) + ' 行' if ranges else '仅归档'


def _proposal(item, user):
    form = item['form']
    if form == 'ranges':
        pairs = item.get('ranges', [])
        if not pairs:
            return '区间格式无效'
        suffix = '…' if len(pairs) < item.get('range_count', 0) else ''
        return _ranges(pairs) + suffix
    if form == 'empty':
        return '归档 []' if user else '全文 []'
    if form == 'invalid':
        return '格式无效'
    if user:
        return '缺少区间'
    return '全文（整数）' if form == 'integer' else '全文（仅 ID）'


def _status_rows(header, rows, width):
    cells = [[[('class:heading', title)] for title in header]]
    for row, kept in rows:
        style = 'class:tool.success' if kept else 'class:tool.muted'
        cells.append([[('', str(value))] for value in row[:-1]] + [[(style, row[-1])]])
    yield from table_rows(cells, width)


@dataclass
class CompactSection:
    expanded: bool = False


@dataclass
class CompactMessage(CompactSection):
    summary_rows: int = 1


@dataclass
class CompactRecord:
    before: int
    target: int
    reserve: int
    manual: bool
    recent: int = 0
    keep: int = 0
    sources: dict = field(default_factory=dict)
    diagnostics: dict = field(default_factory=dict)
    sections: dict = field(default_factory=lambda: {
        key: CompactSection() for key in ('choices', 'memory', 'index', 'budget')})
    stats: dict = field(default_factory=dict)
    states: dict = field(default_factory=dict)
    review: list = field(default_factory=list)
    index: list = field(default_factory=list)
    details: dict = field(default_factory=dict)
    archive_detail: Callable[[int], str] | None = None
    messages: dict = field(default_factory=dict)
    index_tokens: int = 0
    elapsed: float = 0
    usage: dict | None = None
    memory: str = ''
    instructions: str = ''
    retained_ranges: dict = field(default_factory=dict)
    selections: list = field(default_factory=list)
    discarded: list = field(default_factory=list)
    fallback: str = ''
    emergency: bool = False
    error: str = ''
    after: int | None = None
    retained: int = 0
    saved: int = 0
    archived: int = 0
    expanded: bool = True

    @property
    def done(self):
        return self.after is not None or bool(self.error)

    def checkpoint(self, data, refs, result):
        # Index text and tool output can be reconstructed from the archive.
        previous = data.get('compact_reports', [])
        row = dict(result, boundary=len(data['messages']), refs=list(refs.items()),
                   before=self.before, target=self.target, reserve=self.reserve, manual=self.manual,
                   keep=self.keep, review=self.review, memory=self.memory, selections=self.selections,
                   diagnostics=self.diagnostics.copy(), instructions=self.instructions)
        return [*previous, row] if isinstance(previous, list) else [row]

    def title(self):
        if self.error:
            return '压缩未完成 · ' + self.error.splitlines()[0]
        if self.after is None:
            stage = '正在生成摘要与保留策略' if self.index else '正在准备上下文压缩'
            return f'{stage} · ≈{self.before:,} tokens'
        label = '已使用本地保留策略' if self.fallback else '上下文已压缩'
        if self.diagnostics.get("status") == "degraded":
            label += ' · 原文选择降级'
        elif 'keep_retry' in self.diagnostics and not self.fallback:
            label += ' · 纠正后已保留'
        if self.emergency:
            label += ' · 已启用应急预算'
        change = self.before - self.after
        direction = '减少' if change >= 0 else '增加'
        return (f'{label} · ≈{self.before:,} → {self.after:,} tokens'
                f' · {direction} {abs(change)/max(1,self.before):.1%}')

    def budget(self, width):
        mode = '手动' if self.manual else '自动'
        yield '', f'{mode}压缩 · 压缩后目标 {self.target:,} · 自动压缩预留 {self.reserve:,} tokens\n'
        yield '', f'近期原文预算 {self.recent:,} · 模型选取预算 {self.keep:,} tokens\n'
        rows = [('历史消息', '条数', '估算 tokens')]
        for role, (count, tokens) in self.stats.items():
            rows.append((ROLES.get(role[0].upper(), role), count, f'{tokens:,}'))
        if self.stats:
            yield from plain_table(rows, width)
        if "user_pressure" in self.diagnostics:
            d = self.diagnostics
            yield '', (f'用户原文目标 {d["user_target"]:,} · {d["user_pressure"]} · 大型消息 {d["user_large"]} 条'
                       f' · 最近 {d["user_recent"]} 条 ≈{d["user_recent_tokens"]:,} tokens\n')
        if self.review:
            yield '', '用户消息审查范围  ' + '、'.join(f'#{i}' for i in self.review) + '\n'
        if self.after is not None:
            yield '', (f'净变化 {self.after-self.before:+,} tokens · 压缩比 {self.before/max(1,self.after):.2f} 倍'
                       f' · 用户内容节省 ≈{self.saved:,} tokens\n')
        for item in self.discarded:
            if item.startswith(('invalid ', 'duplicate ID ', 'role/threshold ', 'ineligible role ')):
                continue  # Already explained inline beside the proposal.
            match = re.match(r'recent (?:limit at archive ID |budget )(\d+)', item)
            if match and int(match[1]) in self.retained_ranges:
                continue
            yield 'class:notice', '筛选说明 · ' + reason(item) + '\n'

    def _index_rows(self, width, interactive=False):
        rows = []
        for i, kind, size, text in self.index:
            limit = max(16, width - (50 if self.after is not None else 28))
            if kind == '命令调用':
                text = text.removeprefix('run_command ').replace(' · run_command ', ' · ', 1)
            if interactive and (self.archive_detail or i in self.details):
                message = self.messages.setdefault(i, CompactMessage())
                text = ('▾ ' if message.expanded else '▸ ') + text
            if i in self.states:
                kind += "·" + LABELS[self.states[i]]
            row = [i, kind, f'{size:,}', _clip(text, limit)]
            if self.after is None:
                rows.append(row)
                continue
            ranges = self.retained_ranges.get(i, [])
            status = '全文保留' if ranges is None else '节选 ' + _ranges(ranges) if ranges else '仅归档'
            if i in self.sources:
                status += ' · ' + self.sources[i]
            rows.append((row + [status], i in self.retained_ranges))
        header = ['编号', '类型', 'tokens', '内容预览']
        if self.after is None:
            yield list(plain_table([header, *rows], width))
        else:
            yield from _status_rows([*header, '原文去向 · 原因'], rows, width)

    def index_table(self, width):
        for parts in self._index_rows(width):
            yield from parts
        if self.after is not None:
            yield self._archive_note()

    @staticmethod
    def _archive_note():
        return 'class:notice', '仅归档的原文退出活跃上下文，仍可从会话历史查回。\n'

    def _decision(self, item, user, selections):
        i = item.get('id')
        source = self.sources.get(i)
        if item['result'] != 'accepted':
            why = REASONS[item['result']]
            return (why + (f' · {source}已保留' if source else ''), False)
        if user and i not in selections:
            return '用户保护 · 未裁剪', False
        if user and selections[i] == []:
            return '已按建议归档', True
        if not source:
            return '未保留 · 超出预算', False
        actual = self.retained_ranges[i]
        extra = '' if actual == selections.get(i) else ' · ' + _ranges(actual)
        return f'已保留{extra} · {source}', True

    def _choice_rows(self):
        d = self.diagnostics
        selections = {i: ranges for i, ranges, _ in self.selections}
        previews = {i: (size, text) for i, _, size, text in self.index}
        rows = []
        for stage, items in [('首次', d.get('keep_items', [])),
                             ('纠正', d.get('keep_retry', {}).get('keep_items', [])),
                             ('裁剪', d.get('user_items', []))]:
            for item in items:
                i = item.get('id')
                size, text = previews.get(i, ('—', ''))
                status, accepted = self._decision(item, stage == '裁剪', selections)
                rows.append(((stage, i if i is not None else '—', _clip(text, 24), size,
                              _proposal(item, stage == '裁剪'), status), accepted))
        return rows

    def choices(self, width):
        header = ('阶段', '编号', '消息预览', 'tokens', '原始建议', '处理结果')
        for parts in _status_rows(header, self._choice_rows(), width):
            yield from parts

    def memory_text(self, width):
        yield '', self.memory + '\n'

    def panels(self):
        if self.after is not None:
            rows = self._choice_rows()
            if rows:
                accepted = sum(ok for _, ok in rows)
                yield 'choices', f'模型建议 · 共 {len(rows)} 项 · 采纳 {accepted} 条', self.choices
        if self.memory:
            yield 'memory', f'上下文摘要 · {len(self.memory):,} 字符', self.memory_text
        yield 'budget', '预算与筛选详情', self.budget
        if self.index:
            yield 'index', f'消息索引 · {len(self.index)} 条 · ≈{self.index_tokens:,} tokens', self.index_table

    def _process(self):
        d = self.diagnostics
        if 'keep_requested' not in d:
            return
        if 'invalid_keep' in d.get('warnings', ()):
            yield 'class:notice', '模型的原文选择格式无效，已忽略。\n'
        elif not d['keep_requested']:
            yield '', '模型未指定额外保留的原文。\n'
        else:
            yield '', (f'首次建议保留 {d["keep_requested"]} 项 · 有效 {d["keep_valid"]} 项'
                       f' · 无效 {d["keep_invalid"]} 项 · 重复 {d["keep_duplicates"]} 项\n')
        if 'keep_retry' in d:
            retry = d['keep_retry']
            result = retry.get('error') or f'重新选择 {retry.get("keep_requested", 0)} 项，有效 {retry.get("keep_valid", 0)} 项'
            yield '', f'首次选择全部无效，已请求纠正一次 · {result}\n'
        if 'keep_retry_skipped' in d:
            why = '没有可选的模型或工具消息' if d['keep_retry_skipped'] == 'no_candidates' else '可用窗口不足'
            yield 'class:notice', f'未请求纠正 · {why}\n'
        if d['keep_requested']:
            added = sum(v == '模型选取' for v in self.sources.values())
            covered = d['keep_retained'] - added
            yield '', (f'模型指定的原文最终保留 {d["keep_retained"]} 条'
                       f' · 近期已覆盖 {covered} 条 · 额外保留 {added} 条\n')

    def summary(self):
        if self.after is not None:
            yield from self._process()
            full = sum(r is None for r in self.retained_ranges.values())
            partial = len(self.retained_ranges) - full
            yield 'class:heading', (f'上下文已就绪 · 全文保留 {full} 条 · 节选 {partial} 条'
                                    f' · 仅归档 {self.archived} 条 · 保留原文 ≈{self.retained:,} tokens\n')
            d = self.diagnostics
            if "user_tokens_after" in d:
                yield '', (f'累计成功 {d["compact_round"]} 次 · 用户原文 ≈{d["user_tokens_before"]:,} → '
                           f'{d["user_tokens_after"]:,} tokens · 节选 {d["user_excerpted"]} 条'
                           f' · 归档 {d["user_archived"]} 条\n')
            if self.sources:
                yield '', ' · '.join(f'{k} {v} 条' for k, v in Counter(self.sources.values()).items()) + '\n'
        if self.fallback:
            yield 'class:tool.running', f'模型压缩失败，改用本地保留策略 · {self.fallback}\n'

    def _usage(self, detailed):
        d = self.diagnostics
        requests = [('压缩请求', d.get('usage') or usage_counts(self.usage))]
        if 'json_fallback' in d:
            yield 'class:notice', '  文本压缩不可用，切换至独立压缩工具\n'
            requests = [('文本压缩', d.get('json_usage')), ('兼容压缩', d.get('usage'))]
        if detailed:
            requests.extend([('精简摘要', d.get('retry_usage')), ('纠正选择', d.get('keep_retry', {}).get('usage'))])
        for label, counts in requests:
            if counts and any(v is not None for v in counts.values()):
                prompt, cached = counts.get('prompt'), counts.get('cached')
                cache = (f' · 命中 {cached/prompt:.1%} · 未缓存 {prompt-cached:,}'
                         if prompt and cached is not None and cached <= prompt else '')
                yield 'class:usage', f'  {label}用量 · {count_line(counts)}{cache}\n'

    def fragments(self, detailed, width, *, panels=True):
        style = 'class:error' if self.error else 'class:tool.running' if self.fallback else 'class:compact'
        yield style, f'• {self.title()} · {self.elapsed:.2f}s\n'
        if self.instructions:
            note = '（未应用）' if self.fallback or self.error else ''
            text = self.instructions if detailed else _clip(' '.join(self.instructions.split()), max(12, width - 24))
            yield 'class:notice', f'  本次压缩要求{note}：{text}\n'
        yield from self._usage(detailed)
        if detailed:
            yield from self.summary()
            if panels:
                for _, title, render in self.panels():
                    yield 'class:heading', title + '\n'
                    yield from render(width)
            if not self.done and self.index:
                yield 'class:compact', f'等待压缩请求返回 · 已用 {self.elapsed:.2f}s\n'
        yield '', '\n'

    def use_sections(self, detailed):
        return self.done and (self.expanded or detailed)

    def _message_records(self, width, section, parts, detailed):
        rows = self._index_rows(width, interactive=True)
        yield section, parts + next(rows)
        for (i, *_), row in zip(self.index, rows):
            message = self.messages[i]
            message.summary_rows = sum(text.count('\n') for _, text in row)
            if message.expanded:
                text = self.archive_detail(i) if self.archive_detail else self.details[i]
                row.append(('', text.rstrip() + '\n'))
                row.append(('class:fold', f'  ▴ 收起 #{i}\n'))
            yield message, row
        yield None, [self._archive_note()]
        if not detailed:
            yield section, [('class:fold', '  ▴ 收起消息索引\n')]

    def records(self, width, detailed=False):
        yield self, list(self.fragments(True, width, panels=False))
        for key, title, render in self.panels():
            section = self.sections[key]
            prefix = '' if detailed else ('  ▾ ' if section.expanded else '  ▸ ')
            parts = [('class:heading', prefix + title + '\n')]
            if detailed or section.expanded:
                if key == 'index' and self.after is not None and (self.details or self.archive_detail):
                    yield from self._message_records(width, section, parts, detailed)
                    continue
                parts.extend(render(width))
                if not detailed:
                    parts.append(('class:fold', '  ▴ 收起\n'))
            yield section, parts


def _restore_report(row, messages, safe):
    boundary = row['boundary']
    if type(boundary) is not int or not 0 <= boundary <= len(messages):
        raise ValueError('Invalid compression boundary')
    check_view(messages, row['refs'], boundary)
    refs = dict(row['refs'])
    report = CompactRecord(row['before'], row['target'], row['reserve'], row['manual'], expanded=False)
    for key in ('keep', 'recent', 'after', 'retained', 'saved', 'archived', 'elapsed', 'emergency',
                'review', 'selections', 'diagnostics', 'discarded'):
        setattr(report, key, row[key])
    for key in ('states', 'sources', 'retained_ranges'):
        setattr(report, key, {int(i): value for i, value in row[key].items()})
    check_view(messages, list(report.retained_ranges.items()), boundary)
    report.memory = safe(row['memory'])
    report.instructions = safe(row.get('instructions', ''))
    report.fallback = report.diagnostics.get('reason', '')
    report.index_tokens = report.diagnostics.get('index_tokens', 0)
    if not set(report.states.values()) <= LABELS.keys():
        raise ValueError('Invalid task state')
    return _with_index(report, messages, refs, safe)


def _with_index(report, messages, refs, safe):
    history_rows(messages, refs, Budgets(), report.index)
    for entry in report.index:
        entry[3] = safe(entry[3])
    report.stats = history_stats(messages, {i: size for i, _, size, _ in report.index})
    names = {c['id']: c['function']['name'] for i in refs for c in messages[i-1].get('tool_calls', ())}

    def detail(i):
        visible = excerpt(messages[i-1], refs[i])
        return safe(message_detail(visible, names.get(visible.get('tool_call_id'))))

    report.archive_detail = detail
    return report


def restore_reports(data, safe):
    """Optional display metadata never controls the active context or tool execution."""
    result = {}
    rows = data.get('compact_reports', [])
    if not isinstance(rows, list):
        return result
    for row in rows:
        try:
            report = _restore_report(row, data['messages'], safe)
            # Exercise saved diagnostics before they reach the interactive renderer.
            list(report.fragments(True, 100, panels=False))
            list(report.budget(100))
            report._choice_rows()
        except (KeyError, ValueError, TypeError, IndexError, AttributeError):
            continue
        result.setdefault(row['boundary'], []).append(report)
    return result
