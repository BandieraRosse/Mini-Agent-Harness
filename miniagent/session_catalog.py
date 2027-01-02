"""Fast picker rows. No sidecar, migration, polling or authoritative cached state."""
import json
from pathlib import Path
import threading

from . import session_checkpoint as snapshots
from .session_journal import read_checkpoint, read_journal, signature


def oversized_row(path):
    # Never treat an unavailable record as empty (bulk cleanup) or read its body.
    return dict(id=path.stem, updated_at='', title='超过安全读取上限，请保留原文件',
                archived=False, status='oversized', model='—', count='—', tokens='—', search='')


def _file_sizes(paths):
    for path in paths:
        try:
            if not path.is_symlink() and path.is_file():
                yield path.stat().st_size
        except FileNotFoundError:
            continue  # The writer may have rotated its journal.


def storage_label(path):
    """Measure only the selected session's files, never load media or follow links."""
    records = sum(_file_sizes([path, path.with_suffix('.jsonl')]))
    records += sum(_file_sizes(snapshots.history_dir(path).glob('*')))
    media = path.with_suffix('.media')
    if media.is_symlink() or media.resolve() != media:
        raise ValueError('Unsafe session media directory')
    sizes = list(_file_sizes(media.glob('*')))
    attachments = sum(sizes)
    return (f'合计 {(records + attachments) / 1048576:.2f} MiB · 记录 {records / 1048576:.2f} MiB'
            f' · 附件 {len(sizes)} 个 {attachments / 1048576:.2f} MiB')


def _metadata(path):
    with path.open('rb') as stream:
        head = stream.read(8192)
        prefix, _, body = head.partition(b',\n  "messages": [')
        if not body:
            prefix, _, body = head.partition(b',\n  "tail": [')
    if body.startswith(b'\n    {'):
        fields = json.loads(prefix + b'}')
        if fields.get('title') and 'last_message_at' in fields and 'status' in fields:
            # Only for listing; message count and usage require a real checkpoint.
            fields['messages'] = []
            return read_journal(path, fields)
    data = read_checkpoint(path)
    return data if data['messages'] else None


def listing(path, data, redact, *, brief=False):
    title = data.get('title') or next((m.get('content', '') for m in data['messages']
                                      if isinstance(m, dict) and m.get('role') == 'user'), '')
    if not isinstance(title, str) or not isinstance(data.get('updated_at', ''), str):
        raise ValueError('Invalid session metadata')
    stamp = data.get('last_message_at') or data.get('updated_at', '')
    row = dict(id=path.stem, updated_at=str(stamp), title=' '.join(redact(title).split())[:90],
               archived=bool(data.get('archived')), status=data.get('status'), model=data.get('model'))
    if not brief:
        usage = data.get('usage') or {}
        row.update(count=len(data['messages']), tokens=sum(usage.get(k) or 0 for k in ('prompt', 'completion')))
    return row


class SessionCatalog:
    def __init__(self):
        self.rows = {}
        self.lock = threading.Lock()
        self.worker = None

    def prewarm(self, session):
        if self.worker is None and session.enabled:
            self.worker = threading.Thread(target=self._warm, args=(session,), name='session-catalog', daemon=True)
            self.worker.start()

    def _warm(self, session):
        try:
            session.list_saved(brief=True)
        except (OSError, ValueError):
            pass  # An unavailable catalog must never prevent starting the terminal.

    def row(self, session, path):
        # Serialize one file, not the whole scan, with the foreground picker.
        with self.lock:
            stamp = signature(path)
            if not stamp[0]:
                return None
            if stamp[0][2] > snapshots.FILE_LIMIT:
                return oversized_row(path)
            saved = self.rows.get(path)
            if saved and saved[0] == stamp:
                return dict(saved[1], title=session.redact(saved[1]['title']))
            try:
                data = _metadata(path)
            except snapshots.CapacityError:
                return oversized_row(path)
            if not data or data.get('id') != path.stem or Path(data['workspace']) != session.workspace:
                return None
            row = listing(path, data, session.redact, brief=True)
            if signature(path) == stamp:
                self.rows[path] = stamp, row
            return dict(row)
