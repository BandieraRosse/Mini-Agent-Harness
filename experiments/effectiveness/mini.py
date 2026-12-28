"""MiniAgent adapter for governance trials. Standalone entry point is a network-free smoke test."""
import argparse
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from experiments.discovery import Discovery
from experiments.verified import inside, prediction, run_agent
from .cases import CASES
from .governance import checkout, inject, snapshot
from .trials import assess, dependencies


class Measurements(Discovery):
    def __init__(self, box, base):
        super().__init__()
        self.box, self.base = box, base
        self.uncached = 0
        self.changes = []

    def on_usage(self, counts):
        if counts['prompt'] is None or counts['cached'] is None:
            self.uncached = None
        elif self.uncached is not None:
            self.uncached += counts['prompt'] - counts['cached']

    def observe(self, calls, results):
        super().observe(calls, results)
        for call in calls:
            event = self.pending[call['id']]
            if event['tool'] == 'read_file':
                try:
                    path = json.loads(call['function']['arguments'])['path']
                except (TypeError, ValueError, KeyError):
                    continue
                event['doc'] = str(path).lower().endswith(('.md', '.markdown'))
        # A model turn may batch edits, or change files via the shell. Capture cumulative states.
        current = prediction(self.box, self.base, temporary=True)
        if current != (self.changes[-1]['patch'] if self.changes else ''):
            self.changes.append(dict(patch=current, uncached=self.uncached))

    def submission(self, row, final):
        def sizes(name, doc=False):
            return [e['tokens'] for e in self.events if e['tool'] == name and 'tokens' in e
                    and e.get('doc', False) == doc]
        complete = self.changes and self.changes[-1]['patch'] == final and self.uncached is not None
        return dict(patch=final, changes=self.changes if complete else [], read=sizes('read_file'),
                    docs=sizes('read_file', True), search=sizes('search_text'),
                    requests=row['requests'], seconds=row['seconds'], input=row['prompt'],
                    cached=row['cached'], output=row['completion'], stop=row['stop'],
                    edit_errors=sum(n for k, n in row['errors'].items() if k.startswith(('write_file/', 'edit_file/'))),
                    lines=sum(e.get('lines', 0) for e in self.events), repeat=sum(e.get('repeat', 0) for e in self.events))


def setup(box):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode='w:gz') as files:
        for name, data in dependencies().items():
            item = tarfile.TarInfo(name)
            item.size = len(data)
            files.addfile(item, io.BytesIO(data))
    command = ['docker', 'exec', '-i', box.container_id, 'sh', '-ec',
               'mkdir /tmp/deps; tar xzf - -C /tmp/deps; git init -q; git add -A; '
               'git -c user.name=fixture -c user.email=fixture@localhost commit -qm start']
    subprocess.run(command, input=archive.getvalue(), check=True, capture_output=True, timeout=45)
    return inside(box, 'git', 'rev-parse', 'HEAD').strip()


@contextmanager
def sandbox(root, image, home, binaries=None):
    cmd = ['docker', 'run', '-d', '--rm', '--pull=never', '--network=none', '--read-only', '--tmpfs', '/tmp:rw,size=256m',
           '--cap-drop=ALL', '--security-opt=no-new-privileges', '--pids-limit=256', '--memory=2g', '--cpus=2',
           '--user', f'{os.getuid()}:{os.getgid()}', '-e', 'HOME=/tmp', '-e', 'PYTHONPATH=/tmp/deps',
           '-v', f'{root}:/testbed', '-w', '/testbed', image, 'sleep', '720']
    if binaries:
        mounts = []
        for name in ('codex', 'rg', 'codex-code-mode-host'):
            path = (binaries / name).resolve(strict=True)
            if not path.is_file() or ':' in str(path):
                raise ValueError('Expected trusted Linux executable')
            mounts.extend(['-v', f'{path}:/opt/cli/{name}:ro'])
        cmd[2:2] = mounts
    cid = subprocess.check_output(cmd, timeout=45, text=True).strip()
    try:
        shell = Path(home) / 'container_sh'
        shell.write_text('#!/bin/sh\nroot=' + shlex.quote(str(root)) + '\n'
                         'exec docker exec -w "/testbed${PWD#"$root"}" ' + shlex.quote(cid) + ' bash "$@"\n',
                         encoding='utf-8')
        shell.chmod(0o700)
        box = SimpleNamespace(container_sh=shell, host_testbed=root, container_id=cid)
        yield box, setup(box)
    finally:
        subprocess.run(['docker', 'rm', '-f', cid], check=True, timeout=30, capture_output=True)


def runtime(args, offline):
    from miniagent.config import Config
    opts = SimpleNamespace(model='gpt-6.3-astra', config=args.config, steps=30, timeout=650,
                           context_tokens=256000, resume_after=None, goal=False)
    if offline:
        endpoint, key, model = 'http://127.0.0.1:1', 'offline-fixture', opts.model
    else:
        sys.path.insert(0, str(args.mini_suite.resolve()))
        try:
            import run_benchmark
            endpoint, key, model = run_benchmark.resolve_endpoint(opts)
        finally:
            sys.path.pop(0)
        if model != opts.model:
            raise ValueError('Model mismatch')
    config = Config(provider='openai', model=model, base_url=endpoint, api_mode='responses',
                    reasoning_effort='high', max_tokens=16384, thinking_display='off', timeout=180)
    return config, key, opts


def solve_mini(args, root, case, *, offline=False):
    config, key, opts = runtime(args, offline)
    with TemporaryDirectory() as home, patch.dict(os.environ, XDG_CONFIG_HOME=home, XDG_DATA_HOME=home,
                                                  MINIAGENT_HOME=home), sandbox(root, args.image, home) as (box, base):
        probe = Measurements(box, base)
        row = run_agent(box, case.prompt, config, key, opts, probe=probe)
        final = prediction(box, base)
        if offline and row['errors']:
            raise RuntimeError('Offline tools failed', row['errors'])
        if any(key in change['patch'] for change in probe.changes) or key in final:
            raise ValueError('Unsafe trial')
        return probe.submission(row, final)


def smoke(args):
    from miniagent.api import ChatClient
    from tests.test_core import call, completion
    archive = snapshot('after')
    case = CASES['defaults']
    with checkout(archive) as root:
        locations = inject(root, case)
        calls = [call('read', '{"path":"AGENTS.md"}', 'read_file'),
                 call('test', '{"command":"python -c \\"import miniagent, prompt_toolkit\\""}', 'run_command')]
        edits = [call(f'edit{i}', json.dumps(dict(path=path, edits=[dict(old_text=wrong, new_text=correct)])),
                      'edit_file') for i, ((path, _), (correct, wrong)) in enumerate(zip(locations, case.mutations))]
        replies = [completion(None, calls), completion(None, edits), completion('verified')]
        for reply in replies:
            reply['usage'] = dict(prompt_tokens=100, completion_tokens=10, prompt_tokens_details=dict(cached_tokens=20))
        with patch.object(ChatClient, 'complete', side_effect=replies):
            data = solve_mini(args, root, case, offline=True)
    row = assess(args.image, archive, 'defaults', data)
    print(data['stop'], row)
    if data['stop'] != 'complete' or row['outcome'] != 'pass' or row.get('first_correct') != 160 or not row['docs']:
        raise SystemExit('Smoke failure')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.set_defaults(config=None)
    smoke(parser.parse_args())
