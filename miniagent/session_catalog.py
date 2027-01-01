"""Fast picker rows. No sidecar, migration, polling or authoritative cached state."""
import json
from pathlib import Path
import threading

from .session_journal import read_checkpoint, read_journal, signature


# Keep existing scalar fields before the large arrays on the next normal save.
_HEADER = ('version', 'id', 'workspace', 'model', 'title', 'archived', 'status',
           'updated_at', 'last_message_at', '_journal_seq', 'messages')


def ordered_checkpoint(data):
    return {key: data[key] for key in _HEADER if key in data} | data


def _metadata(path):
    with path.open('rb') as stream:
        prefix, _, body = stream.read(8192).partition(b',\n  "messages": [')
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
            if not stamp[0] or stamp[0][2] > 32_000_000:
                return None
            saved = self.rows.get(path)
            if saved and saved[0] == stamp:
                return dict(saved[1], title=session.redact(saved[1]['title']))
            data = _metadata(path)
            if not data or data.get('id') != path.stem or Path(data['workspace']) != session.workspace:
                return None
            row = listing(path, data, session.redact, brief=True)
            if signature(path) == stamp:
                self.rows[path] = stamp, row
            return dict(row)
