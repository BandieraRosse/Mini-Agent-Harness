"""Turn-local evidence from dedicated editors. Never infer authorship from Git status."""
from dataclasses import dataclass
from difflib import SequenceMatcher
import hashlib


@dataclass
class FileChange:
    path: str
    tool: str
    before_hash: str | None
    after_hash: str | None
    status: str


def _lines(data):
    return [hashlib.blake2s(line, digest_size=16).digest() for line in data.splitlines(keepends=True)]


def _counts(original, current):
    updated = _lines(current)
    same = sum(block.size for block in SequenceMatcher(None, original, updated).get_matching_blocks())
    return len(updated) - same, len(original) - same


@dataclass
class ChangeSummary:
    rows: list
    expanded: bool = False

    def fragments(self, detailed):
        known = [counts for _, counts in self.rows if counts is not None]
        added = sum(a for a, _ in known)
        removed = sum(d for _, d in known)
        unknown = len(self.rows) - len(known)
        note = f' · 另有 {unknown} 个文件待核对' if unknown else ''
        yield 'class:heading', f'• 编辑工具净修改 {len(known)} 个文件 · +{added} -{removed}{note}\n'
        if detailed:
            for path, counts in self.rows:
                label = f'+{counts[0]} -{counts[1]}' if counts else '待核对，未计入'
                yield '', f'  {path}  {label}\n'
        yield '', '\n'


class ChangeTracker:
    def __init__(self):
        self.records: list[FileChange] = []
        self.pending = {}
        self.tool = ""
        self.originals = {}
        self._remaining = 100_000
        self._before = {}

    def begin(self, tool):
        self.pending.clear()
        self._before.clear()
        self.tool = tool

    def prepare(self, path, before, after):
        original = hashlib.sha256(before).hexdigest() if before is not None else None
        updated = hashlib.sha256(after).hexdigest()
        if path not in self.originals:
            self._before[path] = before or b''
        self.pending[path] = FileChange(path, self.tool, original, updated,
                                        "unchanged" if original == updated else "preflight")

    def applied(self, path):
        self.pending[path].status = "applied"
        if path not in self.originals:
            data = self._before[path]
            lines = _lines(data) if data.count(b'\n') < self._remaining else None
            self.originals[path] = lines
            self._remaining -= len(lines or ())

    def finish(self, result):
        for change in self.pending.values():
            if change.status == "preflight":
                change.after_hash = None
                if result.get("declined"):
                    change.status = "declined"
                elif result.get("error_code") in ("IO_ERROR", "PARTIAL_WRITE", "EDIT_CONFLICT", "OUTCOME_UNKNOWN"):
                    change.status = "unconfirmed"
            self.records.append(change)
        self.pending.clear()
        self._before.clear()

    def summary(self, read_bytes):
        latest, uncertain, created = {}, set(), set()
        for record in self.records:
            if record.status != 'applied':
                continue
            previous = latest.get(record.path)
            if previous and previous.after_hash != record.before_hash:
                uncertain.add(record.path)
            if record.before_hash is None:
                created.add(record.path)
            latest[record.path] = record
        rows = []
        for path, record in latest.items():
            counts = None
            if path not in uncertain and self.originals[path] is not None:
                try:
                    current = read_bytes(path)
                    if hashlib.sha256(current).hexdigest() == record.after_hash:
                        counts = _counts(self.originals[path], current)
                except (OSError, ValueError):
                    pass
            if counts != (0, 0) or path in created:
                rows.append((path, counts))
        return ChangeSummary(rows) if rows else None

    def needs_review(self, read_bytes):
        """Compare only explicitly edited paths on demand, without claiming who changed them."""
        latest = {c.path: c for c in self.records if c.status in ("applied", "unconfirmed")}
        changed = []
        for path, record in latest.items():
            try:
                if record.after_hash and hashlib.sha256(read_bytes(path)).hexdigest() == record.after_hash:
                    continue
            except (OSError, ValueError):
                pass
            changed.append(path)
        return changed
