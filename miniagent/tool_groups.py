"""Fold only adjacent, successful workspace reads in a single response."""
from dataclasses import dataclass
from itertools import groupby

from .presentation import ToolRecord

READS = {'read_file': '读取', 'list_directory': '目录', 'search_text': '检索',
         'find_files': '查找', 'list_symbols': '符号'}


@dataclass
class Fold:
    expanded: bool = False


def _key(event):
    if (isinstance(event, ToolRecord) and event.name in READS and not event.interrupted
            and not event.streaming and not event.review and not event.compact_hidden
            and event.result and event.result.get('ok') is True):
        return event.group
    return None


def _heading(records):
    first = records[0]
    if first.fold is None:
        first.fold = Fold()
    parts = [f'{label} {count} 次' for name, label in READS.items()
             if (count := sum(r.name == name for r in records))]
    if first.round_number:
        parts.insert(0, f'第 {first.round_number} 轮')
    if all(r.started_ms is not None and r.elapsed is not None for r in records):
        start = min(r.started_ms for r in records)
        end = max(r.started_ms / 1000 + r.elapsed for r in records)
        parts.append(f'{end - start / 1000:.2f}s')
    if all(r.result_tokens is not None for r in records):
        parts.append(f'结果 ≈{sum(r.result_tokens for r in records):,} tokens')
    prefix = '▾' if first.fold.expanded else '▸'
    return first.fold, [('class:heading', f'{prefix} 已探索 · ' + ' · '.join(parts) + '\n')]


def grouped(events):
    for key, items in groupby(events, key=_key):
        if key is None:
            yield from items
            continue
        records = list(items)
        if len(records) > 1:
            fold, parts = _heading(records)
            yield fold, parts
            if not fold.expanded:
                continue
        yield from records
