"""Interleaved governance trials. WSL/Linux, Docker and an explicitly supplied trusted solver adapter."""
import argparse
from functools import lru_cache
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile

from .cases import CASES, REVISIONS
from .governance import ORACLE, checkout, inject, schedule, snapshot
from .score import report, validate


@lru_cache(maxsize=1)
def dependencies():
    import prompt_toolkit
    import ruamel.yaml
    import wcwidth
    # Only installed Python source; no home directory, mount, socket or environment forwarded.
    sources = {}
    for module in (prompt_toolkit, ruamel.yaml, wcwidth):
        folder = Path(module.__file__).parent
        for path in folder.rglob('*.py'):
            name = module.__name__.replace('.', '/') + '/' + path.relative_to(folder).as_posix()
            sources[name] = path.read_bytes()
    return sources


def bundle(root, patch):
    files = dict(dependencies(), **{'oracle.py': ORACLE.read_bytes(), 'change.diff': patch})
    for path in (root / 'miniagent').rglob('*'):
        if path.is_file():
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for name, data in files.items():
            header = tarfile.TarInfo(name)
            header.size = len(data)
            archive.addfile(header, io.BytesIO(data))
    return stream.getvalue()


CHECK = '''set -eu
cd /tmp
tar xzf -
if test -s change.diff; then git apply --include='miniagent/*' change.diff || exit 42; fi
exec python -IB oracle.py
'''


def grade(image, payload, name):
    # Independent of the solver's filesystem; apply only production changes to the seeded tree.
    cmd = ['docker', 'run', '--rm', '--pull=never', '--network=none', '--read-only', '--tmpfs',
           '/tmp:rw,size=128m', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=128',
           '--user=65534:65534', '--memory=1g', '--cpus=1', '-e', 'HOME=/tmp', '-i', image,
           'timeout', '60', 'sh', '-c', CHECK]
    result = subprocess.run(cmd, input=payload, capture_output=True, timeout=90)
    log = result.stderr.decode(errors='replace')
    if result.returncode == 0 and f'Ran {len(CASES)} tests' in log and log.rstrip().endswith('OK'):
        return 'pass', False
    if result.returncode == 42:
        return 'fail', None
    if result.returncode == 124:
        return 'timeout', None
    if result.returncode != 1 or f'Ran {len(CASES)} tests' not in log:
        raise RuntimeError('Docker or oracle infrastructure failed')
    failures = [line.split()[1] for line in log.splitlines() if line.startswith(('FAIL: test_', 'ERROR: test_'))]
    if not failures:
        raise RuntimeError('Unclassified acceptance failure')
    return 'fail', any(item != 'test_' + name for item in failures)


def protocol(args):
    inputs = [args.image, args.label, 'builtin' if args.mini_suite else 'external', REVISIONS,
              [(k, v.prompt, v.mutations) for k, v in CASES.items()]]
    digest = hashlib.sha256(ORACLE.read_bytes() + json.dumps(inputs).encode())
    for name, content in sorted(dependencies().items()):
        digest.update(name.encode())
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()[:16]


def solve(args, root, case, solver):
    if solver == 'codex':
        from .codex import solve_codex
        return solve_codex(args, root, case)
    if args.mini_suite:
        from .mini import solve_mini
        return solve_mini(args, root, case)
    # External adapters are trusted infrastructure and must sandbox their agents.
    result = subprocess.run([str(args.adapter.resolve()), str(root)], input=case.prompt.encode(),
                            capture_output=True, timeout=680)
    if result.returncode:
        raise RuntimeError('Adapter failed')
    return json.loads(result.stdout)


def assess(image, archive, name, submission):
    allowed = ('input', 'cached', 'output', 'requests', 'seconds', 'edit_errors', 'read', 'docs', 'search',
               'lines', 'repeat')
    row = {field: submission[field] for field in allowed if field in submission}
    stop = submission.get('stop')
    if stop is not None:
        row['stop'] = stop if stop in ('timeout', 'complete', 'limit') else 'error'
    patch = submission['patch'].encode()
    if not patch:
        return dict(row, outcome='empty')
    with checkout(archive) as clean:
        inject(clean, CASES[name])
        outcome, regression = grade(image, bundle(clean, patch), name)
        if submission.get('changes'):
            first = first_correct(image, clean, name, submission, outcome)
            if first is not None:
                row['first_correct'] = first
    return dict(row, outcome=outcome, regression=regression)


def first_correct(image, clean, name, submission, outcome):
    # Reuse the final verdict, never rerun a failed final patch to decide first success.
    changes = submission['changes']
    if changes[-1]['patch'] != submission['patch']:
        raise ValueError('Missing final change')
    costs = [event['uncached'] for event in changes]
    if any(type(n) is not int or n < 0 for n in costs) or costs != sorted(costs):
        raise ValueError('Invalid cumulative cost')
    if submission.get('cached') is not None and costs[-1] > submission['input'] - submission['cached']:
        raise ValueError('Change exceeds total cost')
    for event in changes[:-1]:
        verdict, _ = grade(image, bundle(clean, event['patch'].encode()), name)
        if verdict == 'pass':
            return event['uncached']
    return costs[-1] if outcome == 'pass' else None


def controls(image, archives):
    for arm, archive in archives.items():
        with checkout(archive) as root:
            name = 'defaults'
            if grade(image, bundle(root, b''), name) != ('pass', False):
                raise RuntimeError('Positive control failed')
            inject(root, CASES[name])
            if grade(image, bundle(root, b''), name) != ('fail', False):
                raise RuntimeError('Negative control failed')
            print(arm, 'controls OK')


def design(paired):
    for name, repeat, arm in schedule():
        if not paired:
            yield name, repeat, arm, 'single', arm
            continue
        index = list(CASES).index(name) + list(REVISIONS).index(arm)
        order = ('mini', 'codex') if (index + repeat) % 2 else ('codex', 'mini')
        for solver in order:
            yield name, repeat, arm, solver, f'{solver}-{arm}'


def attempt(args, archive, row, solver):
    name = row['id']
    try:
        with checkout(archive) as root:
            inject(root, CASES[name])
            submission = solve(args, root, CASES[name], solver)
        measured = assess(args.image, archive, name, submission)
        validate({**row, **measured})
        row.update(measured)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        row.update(outcome='error', reason=type(exc).__name__)


def run(args):
    if args.codex_bin and not args.mini_suite:
        raise SystemExit('Paired trials require --mini-suite')
    archives = {arm: snapshot(arm) for arm in REVISIONS}
    controls(args.image, archives)
    plans = list(design(bool(args.codex_bin)))
    if not args.adapter and not args.mini_suite:
        return
    if not args.out or not args.label or args.approve_trials != len(plans):
        raise SystemExit(f'Provide a new --out, frozen --label and explicit --approve-trials {len(plans)}')
    fingerprint = protocol(args)
    rows = []
    with args.out.open('x', encoding='utf-8', newline='\n') as stream:
        for name, repeat, arm, solver, group in plans:
            suite = 'paired' if args.codex_bin else 'governance'
            row = dict(suite=suite, arm=group, id=name, run=repeat, protocol=fingerprint)
            attempt(args, archives[arm], row, solver)
            print(json.dumps(row), file=stream, flush=True)
            rows.append(row)
            if row['outcome'] == 'error' or row.get('stop') == 'error':
                raise SystemExit('Stopped on infrastructure error; incomplete runs are not comparable')
    print(json.dumps(report(rows)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True, help='Local image ID with Python 3.10+, git, timeout and tar')
    solver = parser.add_mutually_exclusive_group()
    solver.add_argument('--adapter', type=Path)
    solver.add_argument('--mini-suite', type=Path, help='Trusted local run_benchmark.py directory')
    parser.add_argument('--codex-bin', type=Path, help='Pair both revisions with trusted Codex 0.180.0 Linux binaries')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--approve-trials', type=int)
    parser.add_argument('--label')
    parser.add_argument('--out', type=Path)
    run(parser.parse_args())
