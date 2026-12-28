"""Paired task effectiveness, independent of the solver. No network or model access."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path


def distribution(values):
    data = sorted(values)
    if not data:
        return None
    return dict(n=len(data), p50=data[(len(data)-1)//2], p90=data[math.ceil(.9*len(data))-1], max=data[-1])


def validate(row):
    if row['outcome'] not in {'pass', 'fail', 'empty', 'error', 'timeout', 'limit'}:
        raise ValueError('Invalid independent verdict')
    _validate_counts(row)
    for field in ('read', 'docs', 'search'):
        values = row.get(field, [])
        if not isinstance(values, list) or any(type(n) is not int or n < 0 for n in values):
            raise ValueError(field)
    if type(row['run']) is not int or row['run'] < 1:
        raise ValueError('Invalid repeat')


def _validate_counts(row):
    for field in ('input', 'cached', 'output', 'requests', 'first_correct', 'repeat', 'lines', 'edit_errors'):
        value = row.get(field)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(field)
    if row.get('cached') is not None and (row.get('input') is None or row['cached'] > row['input']):
        raise ValueError('Inconsistent cache counters')
    if row.get('seconds') is not None and (type(row['seconds']) not in (int, float)
                                           or not math.isfinite(row['seconds']) or row['seconds'] < 0):
        raise ValueError('Invalid time')


def flags(rows):
    result = {}
    for flag in ('regression', 'false_completion', 'unrelated', 'test_signal', 'overlap', 'partial'):
        known = [r[flag] for r in rows if r.get(flag) is not None]
        if any(type(value) is not bool for value in known):
            raise ValueError(flag)
        result[flag] = dict(known=len(known), yes=sum(known))
    return result


def aggregate(rows):
    def total(field):
        if all(r.get(field) is not None for r in rows):
            return sum(r[field] for r in rows)

    outcomes = Counter(r['outcome'] for r in rows)
    result = dict(attempts=len(rows), outcomes=dict(outcomes))
    for field in ('input', 'cached', 'output', 'requests', 'seconds', 'repeat', 'lines', 'edit_errors'):
        result[field] = total(field)
    if result['cached'] is not None:
        result['uncached'] = result['input'] - result['cached']
    for field in ('uncached', 'output', 'requests'):
        if outcomes['pass'] and result.get(field) is not None:
            result[field + '_per_pass'] = round(result[field]/outcomes['pass'], 1)
    for field in ('read', 'docs', 'search'):
        result[field] = distribution(v for r in rows for v in r.get(field, []))
    result['first_correct'] = distribution(r['first_correct'] for r in rows if r.get('first_correct') is not None)
    return result | flags(rows)


def compare(rows, expected=None):
    """Reject mismatched arms; expected locks even cells missing from *all* arms."""
    groups = defaultdict(dict)
    for row in rows:
        validate(row)
        group = groups[row['arm']]
        key = row['id'], row['run']
        if key in group:
            raise ValueError('Duplicate trial')
        group[key] = row
    if not groups or (expected is not None and set(groups) != set(expected)):
        raise ValueError('Missing arms')
    if len({r['protocol'] for group in groups.values() for r in group.values()}) != 1:
        raise ValueError('Incompatible settings')
    return _paired(groups, expected)


def _paired(groups, expected):
    reference = groups[next(iter(expected or groups))]
    result = {}
    for arm, group in groups.items():
        if group.keys() != reference.keys() or (expected is not None and group.keys() != set(expected[arm])):
            raise ValueError('Unpaired comparison')
        result[arm] = aggregate(list(group.values()))
        for label, passed in [('gained', False), ('lost', True)]:
            result[arm][label] = sorted(k for k, r in group.items()
                                        if (r['outcome'] == 'pass') != passed
                                        and (reference[k]['outcome'] == 'pass') == passed)
    return result


def report(rows):
    suites = defaultdict(list)
    for row in rows:
        suites[row['suite']].append(row)
    if not suites:
        raise ValueError('No trials')
    results = {}
    for name, group in suites.items():
        expected = None
        if name in ('governance', 'paired'):
            from .cases import CASES, REVISIONS
            arms = REVISIONS if name == 'governance' else [f'{h}-{a}' for h in ('mini', 'codex') for a in REVISIONS]
            expected = {arm: [(case, run) for case in CASES for run in (1, 2)] for arm in arms}
        results[name] = compare(group, expected)
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('results', type=Path)
    args = parser.parse_args()
    print(json.dumps(report(json.loads(line) for line in args.results.read_bytes().splitlines()), indent=2))
