"""Snapshots, transport boundaries, recovery and image command behavior."""
import base64
import json
import struct
import tempfile
from tests.storage_case import StorageCase
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import images
from miniagent.api import ChatClient, APIError
from miniagent.capture import capture
from miniagent.config import Config
from miniagent.core import Agent
from miniagent.sessions import Session
from tests import test_cli_interaction
from tests.test_core import completion, call


def png():
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", 128, 128, 8, 2, 0, 0, 0)
    rows = (b"\0" + b"\xff\0\0" * 128) * 128
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


class ImageTests(StorageCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.session = self.open_session()
        self.config = Config()
        self.ui = Mock(take_pending_inputs=Mock(return_value=[]))
        self.tools = SimpleNamespace(schemas=[], execute=Mock(return_value={"ok": True}))

    def open_session(self, save=True):
        session = Session(self.root, "deepseek", "deepseek-flash", save=save)
        self.addCleanup(session.close)
        return session

    def agent(self, *replies):
        self.client = Mock(config=self.config)
        self.client.complete.side_effect = replies
        return Agent(self.client, self.session, self.tools, [], self.ui)

    def test_legacy_chat_attachment_remains_available_on_sibling_endpoint(self):
        import hashlib
        refs = images.snapshot(self.session, self.config, [png()])
        refs["destination"] = hashlib.sha256((self.config.api_base + "/chat/completions").encode()).hexdigest()
        self.session.append({"role": "user", "content": "test", "images": refs})
        self.assertEqual(images.archived(self.session, 1, self.config), [png()])
        with self.assertRaises(ValueError):
            images.archived(self.session, 1, Config(base_url="https://api.deepseek.com/other"))

    def test_payloads_and_no_replay_after_task(self):
        agent = self.agent(completion(None, [call("a")]), completion(), completion())
        self.assertTrue(agent.run("inspect", attachments=[png(), png()]))
        self.assertTrue(agent.run("next"))
        first, second, third = [c.args[0] for c in self.client.complete.call_args_list]
        for request in (first, second):
            self.assertEqual(len(request[0]["input_images"]), 2)
            self.assertNotIn("images", request[0])
            for config in [Config(), Config(provider="openai", model="gpt-4o")]:
                payload = ChatClient(config, "secret")._payload(request, [], True)
                parts = payload["input" if config.uses_responses else "messages"][0]["content"]
                self.assertEqual(len(parts), 3)
                if config.uses_responses:
                    self.assertEqual(parts[1]["type"], "input_image")
                    url = parts[1]["image_url"]
                else:
                    self.assertEqual(parts[1]["type"], "image_url")
                    url = parts[1]["image_url"]["url"]
                self.assertEqual(base64.b64decode(url.split(",")[1]), png())
        self.assertNotIn("base64", json.dumps(third))
        self.assertNotIn("base64", self.session.path.read_text())
        self.assertNotIn("base64", str(self.ui.mock_calls))
        self.assertEqual(len(list(self.session.directory.rglob("*.media/*"))), 1)

    def test_resume_interrupted_task_and_compression(self):
        agent = self.agent(APIError("interrupted"))
        with self.assertRaises(APIError):
            agent.run("look", attachments=[png()])
        self.session.close()
        self.session = self.open_session().load("latest")
        self.assertEqual(images.reserve(self.session), 256)
        refs = self.session.messages[0]['images']
        estimates = refs.pop('estimates')
        self.assertEqual(images.reserve(self.session), 4096)  # legacy snapshot
        refs['estimates'] = estimates
        agent = self.agent(APIError("compression failed"), completion())
        agent.compact(force=True)
        self.assertTrue(agent.run())
        self.assertNotIn("base64", str(self.client.complete.call_args_list[0]))
        self.assertIn("data:image/png", str(self.client.complete.call_args_list[1]))
        self.assertEqual(images.reserve(self.session), 0)
        self.tools.execute.assert_not_called()

    def test_corrupt_attachment_or_changed_endpoint_fails_closed(self):
        agent = self.agent(APIError("interrupted"))
        with self.assertRaises(APIError):
            agent.run("look", attachments=[png()])
        with self.assertRaises(ValueError):
            images.archived(self.session, 1, Config(base_url="https://other.test"))
        path = next(self.session.directory.rglob("*.media/*"))
        path.write_bytes(b"bad")
        with self.assertRaises(ValueError):
            agent.run()
        self.assertEqual(self.client.complete.call_count, 1)
        path.unlink()
        with self.assertRaises(ValueError):
            images.archived(self.session, 1)

    def test_limits_capabilities_and_invalid_metadata(self):
        for data in (b"", b"text", b"x" * (images.MAX_BYTES + 1)):
            with self.assertRaises(ValueError):
                images.mime(data)
        for value in (None, {}, {"hashes": ["../data"], "destination": "a" * 64}):
            with self.assertRaises(ValueError):
                images.validate_refs(value)
        self.assertFalse(images.supported(Config(model="deepseek-v4-pro"), "auto"))
        self.assertFalse(images.supported(Config(), "off"))
        self.assertTrue(images.supported(Config(model="custom"), "on"))
        agent = self.agent()
        with self.assertRaises(ValueError):
            agent.run("big", attachments=[png()] * 5)
        agent.vision = "off"
        with self.assertRaises(ValueError):
            agent.run("off", attachments=[png()])
        self.client.complete.assert_not_called()

    def test_memory_only_and_budget(self):
        self.session = self.open_session(False)
        agent = self.agent()
        agent.context_tokens = 16384
        with self.assertRaises(ValueError):
            agent.run("big", attachments=[png()] * 2)
        self.assertEqual(images.archived(self.session, 1), [png(), png()])
        self.assertFalse((self.root / ".miniagent").exists())
        self.client.complete.assert_not_called()

    def test_clipboard_and_screenshot(self):
        def fake(command, **kwargs):
            if command[0] in ("wl-paste", "xclip"):
                kwargs["stdout"].write(png())
            else:
                Path(command[-1]).write_bytes(png())
        with patch("miniagent.capture.sys.platform", "linux"), patch("miniagent.capture.shutil.which", return_value=True), \
                patch("miniagent.capture.subprocess.run", side_effect=fake):
            self.assertEqual(capture("paste"), png())
            self.assertEqual(capture("screenshot"), png())

    def test_cli_attaches_clears_and_restores(self):
        (self.root / "a b.png").write_bytes(png())
        options = ["--provider", "deepseek", "--model", "deepseek-flash"]
        invoke = test_cli_interaction.CLIInteractionTests.invoke
        self.workspace = self.root
        with patch("miniagent.commands.capture", return_value=png()):
            status, output, requests, _ = invoke(self,
                '/image paste\n/image clear\n/image "a b.png"\nfirst\n/image #1\nsecond\n/image screenshot\n/new\nthird\n/quit\n',
                [completion(), completion(), completion()], options)
        self.assertEqual(status, 0)
        self.assertNotIn("base64", output)
        self.assertEqual([str(req).count("data:image/png") for req in requests], [1, 1, 0])
        status, _, requests, _ = invoke(self, "", [completion()], [*options, "-i", "a b.png", "look"])
        self.assertEqual(status, 0)
        self.assertIn("data:image/png", str(requests))
        for path in ("../outside.png", ".miniagent/sessions/secret.png"):
            status, _, requests, _ = invoke(self, "", [], [*options, "-i", path, "look"])
            self.assertEqual(status, 1)
            self.assertFalse(requests)

    def test_provider_error_does_not_echo_attachment(self):
        client = ChatClient(self.config, "test-secret")
        error = client._error_body(b'{"error":{"message":"unexpected data:image/png;base64,untrusted"}}')
        self.assertNotIn("untrusted", error)

    def test_new_session_does_not_follow_external_image_directory(self):
        self.session.directory.mkdir(parents=True)
        target = self.root / "outside"
        target.mkdir()
        link = self.session.directory / (self.session.data["id"] + ".media")
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Directory symlinks unavailable")
        with self.assertRaises(ValueError):
            images.snapshot(self.session, self.config, [png()])
        self.assertEqual(list(target.iterdir()), [])

    def test_validated_wire_only_and_compacted_fallback(self):
        from miniagent.sessions import validate_attachments
        with self.assertRaises(ValueError):
            validate_attachments([{"role": "user", "input_images": ["fake"]}])
        refs = images.snapshot(self.session, self.config, [png()])
        self.session.data.update(status="running", active_turn={})
        self.session.append({"role": "user", "content": "look", "images": refs})
        compacted = [{"role": "user", "content": "prior context"}]
        projected = images.attach(compacted, self.session, self.config, "auto")
        self.assertIn("input_images", projected[-1])
        self.assertEqual(len(compacted), 1)
