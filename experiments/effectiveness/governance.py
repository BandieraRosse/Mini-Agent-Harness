"""Offline calibration on trusted Git trees only. Never execute submitted changes on the host."""
import argparse
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .cases import CASES, REVISIONS

ROOT = Path(__file__).resolve().parents[2]
ORACLE = Path(__file__).with_name('oracle.py').resolve()


def schedule(repeats=2):
    for run in range(1, repeats + 1):
        for index, name in enumerate(CASES):
            for arm in list(REVISIONS)[::1 if (index + run) % 2 else -1]:
                yield name, run, arm


def snapshot(arm):
    return subprocess.check_output(['git', 'archive', '--format=zip', REVISIONS[arm]], cwd=ROOT)


@contextmanager
def checkout(archive):
    with TemporaryDirectory() as temp, ZipFile(io.BytesIO(archive)) as files:
        root = Path(temp) / 'repo'
        files.extractall(root)
        yield root


def inject(root, case):
    sources = {path: path.read_bytes() for path in (root / 'miniagent').rglob('*.py')}
    locations = []
    for anchor, replacement in case.mutations:
        token = anchor.encode()
        matches = [p for p, raw in sources.items() if token in raw]
        if len(matches) != 1 or sources[matches[0]].count(token) != 1:
            raise ValueError('Ambiguous mutation anchor')
        path, = matches
        raw = sources[path]
        locations.append((path.relative_to(root).as_posix(), raw[:raw.index(token)].count(b'\n') + 1))
        sources[path] = raw.replace(token, replacement.encode())
        path.write_bytes(sources[path])
    return locations


def control(root, fault=None):
    env = dict(os.environ, MINIAGENT_HOME=str(root.parent / 'state'), LOCALAPPDATA=str(root.parent),
               XDG_CONFIG_HOME=str(root.parent))
    command = [sys.executable, '-IB', str(ORACLE)]
    result = subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=60)
    errors = result.stderr.decode(errors='replace')
    if f'Ran {len(CASES)} tests' not in errors:
        raise RuntimeError(errors[-1500:])
    if fault is None and result.returncode == 0:
        return
    if fault and result.returncode == 1 and 'FAILED (failures=1)' in errors and f'FAIL: test_{fault} (' in errors:
        return
    raise RuntimeError(errors[-1500:])


def probe(root, case, locations):
    """Fixed query and first match per file, not a proxy for model success."""
    from miniagent.budget import estimate_tokens, model_observation
    from miniagent.tools import ToolRegistry
    tools = ToolRegistry(root, None, lambda *_: False, str)

    def call(name, **args):
        result = tools.execute(name, args)
        if not result.get('ok'):
            raise RuntimeError(result.get('error_code'))
        message = dict(content=json.dumps(result, ensure_ascii=False))
        return result, estimate_tokens(model_observation(message, name)['content'])

    result, tokens = call('search_text', path='miniagent', include_glob='*.py', query=case.query)
    first, reads, covered = {}, [], set()
    for match in result['matches']:
        first.setdefault(match['path'].replace('\\', '/'), match['line'])
    for path, line in list(first.items())[:3]:
        page, size = call('read_file', path=path, offset=max(1, line-12))
        reads.append(size)
        covered.update((p, n) for p, n in locations if p == path and page['offset'] <= n < page['next_offset'])
    docs, doc_reads = call('search_text', path='docs', include_glob='*.md', query=case.query)
    doc_pages = []
    if docs['matches']:
        item = docs['matches'][0]
        _, size = call('read_file', path=item['path'], offset=max(1, item['line']-4), limit=20)
        doc_pages.append(size)
    return dict(search=[tokens, doc_reads], read=reads, docs=doc_pages, covered=len(covered),
                targets=len(locations), engine=result.get('engine'))


def calibrate():
    for arm in REVISIONS:
        archive = snapshot(arm)
        with checkout(archive) as root:
            control(root)
        for name, case in CASES.items():
            with checkout(archive) as root:
                locations = inject(root, case)
                control(root, name)
                yield dict(arm=arm, id=name, **probe(root, case, locations))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    records = []
    for row in calibrate():
        print(json.dumps(row), flush=True)
        records.append(row)
    if args.out:
        with args.out.open('x', encoding='utf-8', newline='\n') as output:
            for row in records:
                print(json.dumps(row), file=output)
