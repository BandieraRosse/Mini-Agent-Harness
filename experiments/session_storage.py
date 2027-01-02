"""Offline checkpoint comparison. Run from the repository root with python -m experiments.session_storage.

Only use a local, already-redacted MiniAgent checkpoint. No model calls, tool replay,
media reads or changes to the source session. The scratch directory must be private.
"""
import argparse
import ctypes
import gc
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter

from miniagent.security import Redactor
from miniagent.session_checkpoint import _atomic, write_snapshot
from miniagent.session_journal import read_checkpoint, signature


def memory():
    # Peak process commit includes input loading. Also report the pre-save peak.
    if sys.platform != 'win32' or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    stats = (ctypes.c_uint64 * 10)()
    if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(-1), stats, 80):
        raise ctypes.WinError()
    return [round(stats[i] / 2**20, 2) for i in (9, 8)]


def legacy(path, data, redact):
    text = json.dumps(redact.value(data), ensure_ascii=False, indent=2) + '\n'
    with _atomic(path) as stream:
        stream.write(text.encode('utf-8'))


def sample(directory, mode, data):
    path = directory / 'benchmark.json'
    verified = {}
    redact = Redactor()
    results = {'mode': mode, 'messages': len(data['messages']), 'start_mib': memory()}
    for step in ('first', 'update'):
        if step == 'update':
            data['messages'].append({'role': 'user', 'content': 'next'})
        start = perf_counter()
        if mode == 'legacy':
            legacy(path, data, redact)
        else:
            verified = write_snapshot(path, data, redact, verified)
        results[step + '_ms'] = round((perf_counter() - start) * 1000)
        results[step + '_mib'] = memory()
    results['root_bytes'] = path.stat().st_size
    results['disk_bytes'] = sum(f.stat().st_size for f in directory.rglob('*') if f.is_file())
    gc.collect()
    if mode == 'legacy':
        results['legacy_readable'] = path.stat().st_size <= 32_000_000
    for key in ('read', 'reread'):
        start = perf_counter()
        # Time the old parser even if its original 32 MB guard would have refused the file.
        loaded = json.loads(path.read_text(encoding='utf-8')) if mode == 'legacy' else read_checkpoint(path)
        results[key + '_ms'] = round((perf_counter() - start) * 1000)
        results[key + '_mib'] = memory()
        if loaded != data:
            raise ValueError('Checkpoint did not round trip')
        del loaded
    print(json.dumps(results), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkpoint', type=Path, help='optional sessions/<ID>.json, otherwise 40 MiB synthetic')
    parser.add_argument('--worker', choices=['legacy', 'segmented'], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        stream = sys.stdin.buffer
        data = json.loads(stream.readline())
        data['messages'] = [json.loads(line) for line in stream]
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            sample(Path(tmp), args.worker, data)
        return
    if path := args.checkpoint:
        if (path.parent.name != 'sessions' or path.suffix != '.json' or path.is_symlink()
                or not path.stem.replace('-', '').isalnum() or not path.is_file()):
            parser.error('Expected a regular sessions/<ID>.json checkpoint')
        stamp = signature(path)
        data = read_checkpoint(path)
        if signature(path) != stamp or data.get('id') != path.stem:
            parser.error('Source changed or identity mismatch')
    else:
        data = {'version': 1, 'messages': [{'role': 'user', 'content': f'{i} 🌳' + 'x' * 8192}
                                           for i in range(5120)]}
    # Feed one message per line so decoding the fixture doesn't mask the save peak.
    data = Redactor().value(data)
    messages = data.pop('messages')
    raw = b'\n'.join(json.dumps(item, ensure_ascii=False).encode() for item in (data, *messages))
    for mode in ('legacy', 'segmented'):
        subprocess.run([sys.executable, '-B', '-m', 'experiments.session_storage', '--worker', mode],
                       input=raw, check=True)


if __name__ == '__main__':
    main()
