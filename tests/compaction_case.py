import json
import tempfile
from tests.storage_case import StorageCase
from pathlib import Path
from unittest.mock import Mock
from types import SimpleNamespace

from miniagent.core import Agent
from miniagent.sessions import Session


class CompactionCase(StorageCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.session = Session(Path(directory.name), "deepseek", "test")
        self.addCleanup(self.session.close)
        self.client = Mock(config=SimpleNamespace(max_tokens=5000))
        self.agent = Agent(self.client, self.session, SimpleNamespace(schemas=[]), [], Mock())
        self.raw = self.session.messages

    def reply(self, summary="known facts", keep=(), users=(), states=None):
        args = json.dumps(dict(summary=summary, keep=keep, compress_users=users, user_states=states))
        self.client.complete.return_value = {"choices": [{"message": {"tool_calls": [
            {"function": {"name": "compact_context", "arguments": args}}]}}]}

    def command(self, output, **options):
        call = dict(id="cmd", type="function", function=dict(name="run_command",
                    arguments=json.dumps({"command": "gcc --version"})))
        result = dict(ok=True, complete=True, job_id="abcd12345678", exit_code=0, output=output)
        result.update(options)
        self.raw.extend([dict(role="assistant", content=None, tool_calls=[call]),
                         dict(role="tool", tool_call_id="cmd", content=json.dumps(result))])
