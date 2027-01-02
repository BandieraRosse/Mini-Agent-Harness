"""Checkpoint and append-only journal readers for shared session snapshots."""
import json

from . import session_checkpoint as snapshots

JOURNAL_LIMIT = 32_000_000

JOURNAL_FIELDS = ("provider", "model", "updated_at", "last_message_at", "last_user_input_at",
                  "summary", "context_start", "status", "active_turn", "paused_turns", "usage", "current_window", "window_offset",
                  "context_measurement",
                  "goal")


def journal_path(path):
    journal = path.with_suffix('.jsonl')
    if journal.is_symlink():
        raise ValueError('Session journal must not be a symlink')
    return journal


def signature(path):
    def stamp(file):
        try:
            info = file.stat()
            return info.st_ino, info.st_mtime_ns, info.st_size
        except FileNotFoundError:
            return None
    return stamp(path), stamp(journal_path(path))


def append_event(data, counts):
    messages = data['messages']
    state = {key: data[key] for key in JOURNAL_FIELDS if key in data}
    event = {'seq': data['_journal_seq'], 'message': messages[-1], 'state': state}
    if counts is not None:
        event['message_usage'] = counts
    if rows := data.get('request_metrics', {}).get(str(len(messages) - 1)):
        event['request_metrics'] = rows
    # Only the active turn can change between appends.
    key = str((data.get('active_turn') or {}).get('start'))
    if key in data.get('turn_usage', {}):
        event['turn_usage'] = {key: data['turn_usage'][key]}
    return event


def _merge_usage(data, event):
    if 'turn_usage' in event:
        row = event['turn_usage']
        if not isinstance(row, dict) or not isinstance(data.setdefault('turn_usage', {}), dict):
            raise ValueError('Invalid session journal usage')
        data['turn_usage'].update(row)
    if 'request_metrics' in event:
        groups = data.setdefault('request_metrics', {})
        if not isinstance(groups, dict):
            raise ValueError('Invalid request metrics')
        groups[str(len(data['messages']))] = event['request_metrics']
    if 'message_usage' in event:
        rows = data.setdefault("message_usage", {})
        if not isinstance(rows, dict):
            raise ValueError("Invalid message usage")
        rows[str(len(data["messages"]))] = event["message_usage"]


def read_checkpoint(path):
    return read_journal(path, snapshots.read_snapshot(path))


def journal_record(path, event):
    line = (json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8')
    journal = journal_path(path)
    size = journal.stat().st_size if journal.exists() else 0
    return line if size + len(line) <= min(JOURNAL_LIMIT, snapshots.FILE_LIMIT) else None


def read_journal(path, data):
    checkpoint = data.get('_journal_seq', 0)
    if type(checkpoint) is not int or checkpoint < 0:
        raise ValueError('Invalid journal checkpoint sequence')
    journal = journal_path(path)
    if not journal.exists():
        return data
    snapshots.check_size(journal.stat().st_size, snapshots.FILE_LIMIT)
    with journal.open('rb') as stream:
        return _apply_records(data, stream, checkpoint)


def _apply_records(data, stream, checkpoint):
    last = checkpoint
    for line in stream:
        if not line.endswith(b'\n'):
            break  # A crash may leave one incomplete final append, including UTF-8.
        event = json.loads(line)
        if not isinstance(event, dict) or type(event.get('seq')) is not int:
            raise ValueError('Invalid session journal event')
        sequence = event['seq']
        if sequence <= checkpoint:
            continue  # Snapshot committed, but old journal cleanup was interrupted.
        if sequence != last + 1 or not isinstance(event.get('state'), dict) or not isinstance(event.get('message'), dict):
            raise ValueError('Invalid or out-of-order session journal')
        if set(event['state']).difference(JOURNAL_FIELDS):
            raise ValueError('Invalid session journal state')
        data.update(event['state'])
        _merge_usage(data, event)
        data['messages'].append(event['message'])
        last = sequence
    if last != checkpoint:
        data['_journal_seq'] = last
    return data
