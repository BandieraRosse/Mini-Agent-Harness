"""Reconcile archived Verified artifacts, exporting only identifiers, counts and evidence flags."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

from .score import compare

GROUPS = {
    'primary': {'base': ['base-final', 'base-final-b'], 'candidate': ['final-a', 'final-b'],
                'codex': ['cx-final', 'cx-final-b']},
    'pilot': {'base': ['base-eval'], 'codex': ['cx-eval']},
}
SETTINGS = ('model', 'api', 'effort', 'steps', 'timeout', 'max_tokens', 'prompt_sha256')


def load(path):
    return json.loads(path.read_bytes())


def patch_files(path):
    paths = re.findall(rb'^diff --git a/(.+?) b/', path.read_bytes(), re.M)
    if not paths:
        raise ValueError('Missing diff headers')
    return set(paths)


def detail(folder, iid):
    path, = folder.glob(f'logs/run_evaluation/*/*/{iid}/report.json')
    return path.parent, load(path)[iid]


def evidence(root, folder, iid, outcome):
    gold_path, gold = detail(root / 'gold-now', iid)
    target = patch_files(gold_path / 'patch.diff')
    changed = patch_files(folder / (iid + '.patch'))
    flags = dict(gold=gold['resolved'], overlap=bool(target & changed), partial=not target <= changed,
                 extra=len(changed - target))
    if outcome == 'error':
        return flags
    path, grade = detail(folder, iid)
    if grade['resolved'] is not (outcome == 'pass') or not grade['patch_successfully_applied']:
        raise ValueError('Inconsistent grading')
    status = grade['tests_status']
    failures = set(status['PASS_TO_PASS']['failure'])
    shared = set(gold['tests_status']['PASS_TO_PASS']['failure']) & failures
    log = (path / 'test_output.txt').read_bytes()
    flags.update(ftp_failed=len(status['FAIL_TO_PASS']['failure']), ptp_failed=len(failures),
                 shared_failures=len(shared), regression=bool(failures - shared),
                 missing_constant=b"ImportError: cannot import name 'IS_PYPY'" in log,
                 timeout_signal=b'ReadTimeoutError:' in log)
    return flags


def counters(data):
    if 'discovery' in data:
        events = data['discovery']
        sizes = {alias: [e['tokens'] for e in events if e['tool'] == tool and 'tokens' in e]
                 for alias, tool in [('read', 'read_file'), ('search', 'search_text')]}
        sizes.update({key: sum(e.get(key, 0) for e in events) for key in ('lines', 'repeat')})
        errors = sum(n for k, n in data['errors'].items() if k.startswith(('edit_file/', 'write_file/')))
        return dict(**sizes, test_signal=data['first_test_command'] is not None, edit_errors=errors)
    calls = [tag for exchange in data['exchanges'] for _, tag in exchange['calls']]
    return dict(test_signal='test' in calls)


def trials(root, suite, arm, name, run):
    folder = root / name
    manifest = load(folder / 'manifest.json')
    if not manifest.get('commit', manifest.get('harness')).startswith(
            {'base': '1eeaa3c', 'candidate': '48346cf', 'codex': 'codex-cli-0.180.0'}[arm]):
        raise ValueError('Unexpected harness')
    settings = json.dumps([manifest[k] for k in SETTINGS]).encode()
    protocol = hashlib.sha256(settings).hexdigest()[:16]
    report = load(folder / 'miniagent.verified.json')
    ids = manifest['instances']
    outcomes = [(i, verdict) for field, verdict in [('resolved', 'pass'), ('unresolved', 'fail'), ('error', 'error')]
                for i in report[field + '_ids']]
    if sorted(i for i, _ in outcomes) != sorted(ids) or sorted(report['submitted_ids']) != sorted(ids):
        raise ValueError('Incomplete grading')
    for iid, outcome in sorted(outcomes):
        if not re.fullmatch('[a-z0-9_-]+', iid):
            raise ValueError('Invalid instance')
        data = load(folder / (iid + '.json'))
        if data['instance_id'] != iid or data['stop'] != 'complete':
            raise ValueError('Unexpected attempt')
        yield dict(suite=suite, arm=arm, run=run, id=iid, protocol=protocol, outcome=outcome,
                   input=data['prompt'], cached=data['cached'], output=data['completion'],
                   requests=data['requests'], seconds=round(data['seconds'], 2), **counters(data),
                   **evidence(root, folder, iid, outcome))


def collect(root):
    source = Path(__file__).parents[1] / 'results' / 'discovery-20261228.jsonl'
    published = {(r['arm'], r['run'], r['id']): r for r in map(json.loads, source.read_bytes().splitlines())
                 if r['suite'] == 'astra'}
    for suite, arms in GROUPS.items():
        rows = [r for arm, folders in arms.items() for run, name in enumerate(folders, 1)
                for r in trials(root, suite, arm, name, run)]
        compare(rows)
        if suite == 'primary':
            for row in rows:
                old = published.pop((row['arm'], row['run'], row['id']))
                if old['passed'] != (row['outcome'] == 'pass') or any(row[k] != old[k] for k in row.keys() & old.keys()
                                                                      if k != 'suite'):
                    raise ValueError('Contradicts published result')
            if published:
                raise ValueError('Missing published trials')
        yield from rows


def summary(rows):
    for suite in sorted({r['suite'] for r in rows}):
        selected = [r for r in rows if r['suite'] == suite]
        print(suite, len(selected))
        for iid in sorted({r['id'] for r in selected}):
            failed = [r for r in selected if r['id'] == iid and r['outcome'] != 'pass']
            if failed:
                print(iid, len(failed), dict(Counter(k for r in failed for k in (
                    'overlap', 'partial', 'regression', 'missing_constant', 'timeout_signal', 'test_signal'
                ) if r.get(k))))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    rows = list(collect(args.root))
    summary(rows)
    if args.out:
        with args.out.open('x', encoding='utf-8', newline='\n') as stream:
            for row in rows:
                print(json.dumps(row, separators=(',', ':')), file=stream)
