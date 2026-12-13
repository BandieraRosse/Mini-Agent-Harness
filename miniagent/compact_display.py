"""Display a single compression attempt without changing the model's index."""
from dataclasses import dataclass, field
import re

from .budget import usage_counts
from .tables import plain_table


ROLES = {'U': '用户', 'A': '模型', 'T': '工具', 'S': '系统'}
REASONS = {
    'invalid/duplicate ID': '编号无效或重复',
    'role/threshold': '角色或长度不符合审查条件',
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
    values = {k: '未知' if v is None else f'{v:,}' for k, v in usage_counts(usage).items()}
    return (f'输入 {values["prompt"]}（缓存 {values["cached"]}）'
            f' · 输出 {values["completion"]}（推理 {values["reasoning"]}）')


def _ranges(ranges):
    if ranges is None:
        return '沿用当前原文'
    return '、'.join(f'第 {a}–{b} 行' for a, b in ranges) or '仅保留摘要'


@dataclass
class CompactRecord:
    before: int
    target: int
    reserve: int
    manual: bool
    stats: dict = field(default_factory=dict)
    review: list = field(default_factory=list)
    index: str = ''
    index_tokens: int = 0
    elapsed: float = 0
    usage: dict | None = None
    memory: str = ''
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

    def title(self):
        if self.error:
            return '压缩未完成 · ' + self.error.splitlines()[0]
        if self.after is None:
            stage = '正在生成摘要与保留策略' if self.index else '正在准备上下文压缩'
            return f'{stage} · ≈{self.before:,} tokens'
        label = '已使用本地保留策略' if self.fallback else '上下文已压缩'
        if self.emergency:
            label += ' · 已启用应急预算'
        change = self.before - self.after
        direction = '减少' if change >= 0 else '增加'
        return (f'{label} · ≈{self.before:,} → {self.after:,} tokens'
                f' · {direction} {abs(change)/max(1,self.before):.1%}')

    def overview(self, width):
        mode = '手动' if self.manual else '自动'
        yield 'class:heading', f'{mode}压缩 · 目标 {self.target:,} · 预留 {self.reserve:,} tokens\n'
        rows = [('历史消息', '条数', '估算 tokens')]
        for role, (count, tokens) in self.stats.items():
            rows.append((ROLES.get(role[0].upper(), role), count, f'{tokens:,}'))
        if self.stats:
            yield from plain_table(rows, width)
        if self.review:
            yield '', '待审查用户消息  ' + '、'.join(f'#{i}' for i in self.review) + '\n'
        if self.index:
            yield 'class:heading', f'消息索引 · ≈{self.index_tokens:,} tokens\n'
            rows = [('编号', '角色', 'tokens', '行数', '预览', '最终保留') if self.after is not None
                    else ('编号', '角色', 'tokens', '行数', '预览')]
            for line in self.index.splitlines()[1:]:
                rows.append(self._index_row(line))
            yield from plain_table(rows, width)

    def _index_row(self, line):
        parts = line.split(' | ', 4)
        if len(parts) != 5:
            parts = ['', '', '', '', line]
        item, role, size, count, preview = parts
        row = [item, ROLES.get(role, role), size, count, preview]
        if self.after is not None:
            ranges = self.retained_ranges.get(int(item), []) if item.isdecimal() else []
            row.append('已归档' if ranges == [] else '全文' if ranges is None else _ranges(ranges))
        return row

    def details(self, width):
        yield from self.overview(width)
        if self.usage is not None:
            yield 'class:notice', f'压缩请求用量 · {usage_line(self.usage)}\n'
        if self.memory:
            yield 'class:heading', '模型生成的摘要\n'
            yield '', self.memory + '\n'
        if self.selections:
            yield 'class:heading', '模型选择（选取后大小含行号标记，单位为 tokens）\n'
            rows = [('编号', '策略', '范围', '原文', '选取后')]
            for i, kind, ranges, original, selected in self.selections:
                rows.append((i, kind, _ranges(ranges), f'{original:,}', f'{selected:,}'))
            yield from plain_table(rows, width)
        for item in self.discarded:
            yield 'class:notice', '筛选说明 · ' + reason(item) + '\n'
        if self.fallback:
            yield 'class:tool.running', f'模型压缩失败，改用本地保留策略 · {self.fallback}\n'
        if self.after is not None:
            yield '', (f'上下文已就绪 · 净变化 {self.after-self.before:+,} tokens · 压缩比 {self.before/max(1,self.after):.2f} 倍\n'
                       f'本次归档 {self.archived} 条 · 保留原文 ≈{self.retained:,} tokens · 用户内容节省 ≈{self.saved:,} tokens\n')
        if self.error:
            yield 'class:error', self.error + '\n'

    def fragments(self, detailed, width):
        style = 'class:error' if self.error else 'class:tool.running' if self.fallback else 'class:compact'
        yield style, f'{"▾" if detailed else "▸"} {self.title()} · {self.elapsed:.2f}s\n'
        if detailed:
            yield from self.details(width)
            if not self.done and self.index:
                yield 'class:compact', f'等待压缩请求返回 · 已用 {self.elapsed:.2f}s\n'
        yield '', '\n'
