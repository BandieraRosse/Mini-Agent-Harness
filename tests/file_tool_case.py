"""Behavioral checks for bounded reads and changes that preserve existing work."""
from pathlib import Path
import tempfile
from tests.storage_case import StorageCase

from miniagent.tools import (
    ToolRegistry,
)


class FakeProcesses:
    def run(self, **kwargs):
        return {"ok": True, "called": "run", **kwargs}

    def poll(self, job_id, offset=0, **kwargs):
        return {"ok": True, "called": "poll", "job_id": job_id, "offset": offset, **kwargs}

    def cancel(self, job_id):
        return {"ok": True, "called": "cancel", "job_id": job_id}

    def close(self):
        pass


class FileToolCase(StorageCase):
    def setUp(self):
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.approvals = []
        self.registry = ToolRegistry(self.root, FakeProcesses(), self.approve, lambda text: text.replace("SECRET", "[redacted]"))

    def approve(self, kind, detail):
        self.approvals.append((kind, detail))
        return True

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def call(self, name, **arguments):
        return self.registry.execute(name, arguments)
