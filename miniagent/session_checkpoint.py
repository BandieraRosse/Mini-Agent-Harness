"""Atomic session snapshots. The root file, not a directory scan, commits the history."""
from contextlib import contextmanager, suppress
import gzip
import hashlib
import json
import os
import re
import tempfile
import zlib

from .storage import checked

# V1 files written before the writer enforced any limit may already exceed 32 MB.
FILE_LIMIT = 128_000_000
SESSION_LIMIT = 256_000_000
SEGMENT_TARGET = 2 * 1024 * 1024
_HEADER = ('version', 'id', 'workspace', 'model', 'title', 'archived', 'status',
           'updated_at', 'last_message_at', '_journal_seq')


class CapacityError(ValueError):
    """Distinguish an over-budget snapshot from missing or malformed data."""


def check_size(size, limit):
    if size > limit:
        raise CapacityError(f'会话数据超过安全上限（{limit:,} 字节），请保留原文件并新建会话。')


def history_dir(path):
    return checked(path.absolute().with_suffix('.history'))


@contextmanager
def _atomic(path):
    fd, name = tempfile.mkstemp(prefix='.checkpoint-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(name)
        raise


def _sync_history(path):
    # Persist new directory entries before publishing a manifest pointing to them.
    if os.name == 'posix':
        fd = os.open(history_dir(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _batches(messages, redact):
    # Choose boundaries by encoded bytes, independent of append/compaction timing.
    # Never assume that old messages or the set of redaction rules stayed unchanged.
    batch = []
    size = 0
    for message in messages:
        row = _encode(redact.value(message))
        check_size(len(row), FILE_LIMIT)
        if batch and size + len(row) > SEGMENT_TARGET:
            yield batch
            batch = []
            size = 0
        batch.append(row)
        size += len(row) + 1
    yield batch


def _segment_path(root, index, digest):
    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Invalid history segment digest')
    return checked(history_dir(root) / f'{index:06d}-{digest}.json.gz')


def _unpack(part, size, digest):
    check_size(part.stat().st_size, FILE_LIMIT)
    try:
        with gzip.open(part, 'rb') as stream:
            # Bound the decoded bytes too, and consume the trailer (CRC/length).
            blob = stream.read(size + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ValueError('损坏的历史分段，未加载不完整的会话。') from exc
    if len(blob) != size or hashlib.sha256(blob).hexdigest() != digest:
        raise ValueError('历史分段校验失败，未加载不完整的会话。')
    return blob


def _stamp(part):
    info = part.stat()
    return info.st_ino, info.st_mtime_ns, info.st_size


def _freeze(path, index, batch, total, created, verified):
    blob = b'[' + b','.join(batch) + b']'
    check_size(len(blob), FILE_LIMIT)
    check_size(total + len(blob), SESSION_LIMIT)
    digest = hashlib.sha256(blob).hexdigest()
    part = _segment_path(path, index, digest)
    if part.exists():
        # Reopening every unchanged segment can dominate a Windows checkpoint.
        # Trust only this writer's unchanged file identities; readers always hash.
        stamp = _stamp(part)
        if verified.get(part) != stamp:
            _unpack(part, len(blob), digest)
    else:
        part.parent.mkdir(mode=0o700, exist_ok=True)
        with _atomic(part) as stream:
            stream.write(gzip.compress(blob, compresslevel=1, mtime=0))
            check_size(stream.tell(), FILE_LIMIT)
        created.append(part)
        stamp = _stamp(part)
    return [digest, len(blob)], total + len(blob), part, stamp


def _write_root(stream, data, redact, parts, tail):
    # Keep the picker header readable without joining the full Unicode transcript.
    header = {key: data[key] for key in _HEADER if key in data}
    header['version'] = 2 if parts else 1
    stream.write(_encode(redact.value(header))[:-1])
    stream.write(b',\n  "tail": [' if parts else b',\n  "messages": [')
    for index, row in enumerate(tail):
        stream.write(b',\n    ' if index else b'\n    ')
        stream.write(row)
    stream.write(b'\n  ]')
    if parts:
        stream.write(b',\n  "history": ' + _encode(parts))
        stream.write(b',\n  "message_count": ' + _encode(len(data['messages'])))
    for key, value in data.items():
        if key in header or key == 'messages':
            continue
        stream.write(b',\n  ' + _encode(redact(key)) + b': ')
        stream.write(_encode(redact.value(value)))
    stream.write(b'\n}\n')


def write_snapshot(path, data, redact, verified=None):
    """Stage immutable segments first. Only a successful root replace rotates the journal."""
    if path.is_symlink() or {'tail', 'history', 'message_count'}.intersection(data):
        raise ValueError('Invalid session checkpoint destination or reserved fields')
    created, parts, stamps = [], [], {}
    total = 0
    try:
        batches = _batches(data['messages'], redact)
        tail = next(batches)
        for following in batches:
            descriptor, total, part, stamp = _freeze(path, len(parts), tail, total, created, verified or {})
            stamps[part] = stamp
            parts.append(descriptor)
            tail = following
        if created:
            _sync_history(path)
        with _atomic(path) as stream:
            _write_root(stream, data, redact, parts, tail)
            check_size(stream.tell(), FILE_LIMIT)
            check_size(total + stream.tell(), SESSION_LIMIT)
    except Exception:
        for part in created:
            with suppress(OSError):
                part.unlink()
        raise
    return stamps


def _descriptor(value):
    if not isinstance(value, list) or len(value) != 2 or type(value[1]) is not int or value[1] <= 0:
        raise ValueError('Invalid history segment descriptor')
    check_size(value[1], FILE_LIMIT)
    return value


def _read_history(path, data, total):
    parts = data.pop('history', None)
    tail = data.pop('tail', None)
    count = data.pop('message_count', None)
    if not isinstance(parts, list) or not parts or not isinstance(tail, list) or 'messages' in data:
        raise ValueError('Invalid segmented checkpoint')
    messages = []
    for index, descriptor in enumerate(parts):
        digest, size = _descriptor(descriptor)
        part = _segment_path(path, index, digest)
        total += size
        check_size(total, SESSION_LIMIT)
        batch = json.loads(_unpack(part, size, digest))
        if not isinstance(batch, list) or not batch:
            raise ValueError('Invalid history segment')
        messages.extend(batch)
        del batch
    messages.extend(tail)
    if type(count) is not int or count != len(messages):
        raise ValueError('History message count mismatch')
    data.update(version=1, messages=messages)


def read_snapshot(path):
    if path.is_symlink():
        raise ValueError('Unsafe session file')
    size = path.stat().st_size
    check_size(size, FILE_LIMIT)
    data = json.loads(path.read_bytes())
    if isinstance(data, dict) and data.get('version') == 2:
        _read_history(path, data, size)
    if not isinstance(data, dict) or not isinstance(data.get('messages'), list):
        raise ValueError('Invalid session checkpoint')
    return data
