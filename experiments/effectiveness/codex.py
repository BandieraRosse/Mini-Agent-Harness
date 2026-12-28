"""Isolated Codex adapter. Running this module directly only uses scripted responses."""
import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time

from experiments.verified import inside, metrics, prediction
from .cases import CASES
from .governance import checkout, inject, snapshot
from .mini import runtime, sandbox


def fixture(payload):
    if CASES['defaults'].prompt not in json.dumps(payload['input'], ensure_ascii=False):
        raise ValueError('Missing problem statement')
    usage = dict(input_tokens=100, output_tokens=10, total_tokens=110, input_tokens_details=dict(cached_tokens=20))
    response = dict(id='resp_fixture', model=payload['model'])
    text = dict(type='output_text', text='Offline control only.', annotations=[])
    item = dict(type='message', role='assistant', id='msg_fixture', content=[text], status='completed')
    events = [dict(type='response.created', response=dict(response, status='in_progress')),
              dict(type='response.output_item.added', output_index=0, item=dict(item, content=[])),
              dict(type='response.output_text.delta', item_id=item['id'], output_index=0, content_index=0, delta=text['text']),
              dict(type='response.output_item.done', output_index=0, item=item),
              dict(type='response.completed', response=dict(response, usage=usage, output=[item], status='completed'))]
    for event in events:
        yield b'data: ' + json.dumps(event).encode()
        yield b''


def upstream(config, key, payload, remaining):
    import requests
    if not config.endpoint.startswith('https://') or not key:
        raise ValueError('Expected configured HTTPS route')
    headers = {'Authorization': 'Bearer ' + key, 'Accept': 'text/event-stream'}
    with requests.Session() as client:
        client.trust_env = False
        with client.post(config.endpoint, headers=headers, json=payload, stream=True,
                         allow_redirects=False, timeout=(min(30, remaining), min(140, remaining))) as response:
            if response.status_code != 200:
                raise RuntimeError('Provider rejected request')
            yield from response.iter_lines(chunk_size=2048)


def respond(stream, lines):
    from miniagent.budget import usage_counts
    counts = None
    for line in lines:
        if line.startswith(b'data: {'):
            event = json.loads(line[6:])
            if event.get('type') == 'response.completed':
                counts = usage_counts(event['response'].get('usage'))
        stream.write(str(len(line) + 1).encode() + b'\n' + line + b'\n')
        stream.flush()
    stream.write(b'0\n')
    stream.flush()
    if counts is None:
        raise RuntimeError('Incomplete stream')
    return counts


def request(raw, model):
    payload = json.loads(raw)
    if payload.get('model') != model or payload.get('stream') is not True or payload.get('reasoning', {}).get('effort') != 'high':
        raise ValueError('Unexpected model settings')
    if any(item.get('type') not in {'custom', 'function', 'namespace'} for item in payload.get('tools', [])):
        raise ValueError('Unexpected remote tool')
    payload['max_output_tokens'] = 16384
    return payload


def exchange(proc, prompt, settings, offline, usage):
    config, key, opts = settings
    deadline = time.monotonic() + opts.timeout
    proc.stdin.write(json.dumps(prompt).encode() + b'\n')
    proc.stdin.flush()
    while raw := proc.stdout.readline(6000001):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 'timeout'
        if len(usage) >= opts.steps:
            return 'limit'
        payload = request(raw, opts.model)
        lines = fixture(payload) if offline else upstream(config, key, payload, remaining)
        try:
            usage.append(respond(proc.stdin, lines))
        except Exception:
            # Provider exceptions may contain URLs or request details.
            raise RuntimeError('Model transport failure') from None
    code = proc.wait(timeout=10)
    if code == 124:
        return 'timeout'
    return 'complete' if code == 0 and usage else 'error'


def solve_codex(args, root, case, *, offline=False):
    settings = runtime(args, offline)
    source = Path(__file__).with_name('bridge.py').read_text(encoding='utf-8')
    with TemporaryDirectory() as home, sandbox(root, args.image, home, args.codex_bin) as (box, base):
        if inside(box, '/opt/cli/codex', '--version').strip() != 'codex-cli 0.180.0':
            raise ValueError('Unexpected Codex version')
        cmd = ['docker', 'exec', '-i', box.container_id, 'timeout', '650', 'python', '-Iu', '-c', source]
        usage = []
        started = time.monotonic()
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                stop = exchange(proc, case.prompt, settings, offline, usage)
            finally:
                if proc.poll() is None:
                    proc.kill()
        elapsed = time.monotonic() - started
        patch = prediction(box, base)
        if settings[1] in patch:
            raise ValueError('Unsafe trial')
        counts = metrics([], usage)
        return dict(patch=patch, stop=stop, seconds=round(elapsed, 2), requests=len(usage), input=counts['prompt'],
                    cached=counts['cached'], output=counts['completion'])


def smoke(args):
    with checkout(snapshot('after')) as root:
        inject(root, CASES['defaults'])
        row = solve_codex(args, root, CASES['defaults'], offline=True)
    if row.pop('patch') or row['stop'] != 'complete' or row['requests'] != 1 or row['cached'] != 20:
        raise RuntimeError('Unexpected offline result', row)
    print('Codex offline OK', row)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--codex-bin', type=Path, required=True)
    parser.set_defaults(config=None)
    smoke(parser.parse_args())
