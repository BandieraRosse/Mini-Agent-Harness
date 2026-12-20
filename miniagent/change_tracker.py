"""Turn-local evidence from dedicated editors. Never infer authorship from Git status."""
from dataclasses import dataclass
import hashlib


@dataclass
class FileChange:
    path: str
    tool: str
    before_hash: str | None
    after_hash: str | None
    status: str


class ChangeTracker:
    def __init__(self):
        self.records: list[FileChange] = []
        self.pending = {}
        self.tool = ""

    def begin(self, tool):
        self.pending.clear()
        self.tool = tool

    def prepare(self, path, before, after):
        original = hashlib.sha256(before).hexdigest() if before is not None else None
        updated = hashlib.sha256(after).hexdigest()
        self.pending[path] = FileChange(path, self.tool, original, updated,
                                        "unchanged" if original == updated else "preflight")

    def applied(self, path):
        self.pending[path].status = "applied"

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
