"""Storage and media boundaries, with no network or real model."""
import base64
import json
import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from miniagent import images, storage
from miniagent.config import Config, user_directory
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from tests.storage_case import StorageCase
from tests.test_images import png
from tests.test_audio import wav


class WorkspaceTests(StorageCase):
    def test_user_config_stays_in_temporary_storage(self):
        self.assertTrue(user_directory().resolve().is_relative_to(storage.home()))

    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def session(self, path):
        path.mkdir(parents=True, exist_ok=True)
        session = Session(path, "openai", "test")
        self.addCleanup(session.close)
        return session

    def test_same_basename_isolated_and_wrong_workspace_rejected(self):
        a = self.session(self.root / "a/shop")
        b = self.session(self.root / "b/shop")
        for session in (a, b):
            session.append(dict(role="user", content="hello"))
            session.append(dict(role="assistant", content="done"))
            self.assertEqual(list(session.workspace.iterdir()), [])
        self.assertNotEqual(a.directory, b.directory)
        self.assertEqual({i["path"] for i in storage.workspaces()}, {str(a.workspace), str(b.workspace)})
        shutil.copyfile(a.path, b.directory / a.path.name)
        self.assertEqual([item["id"] for item in b.list_saved()], [b.data["id"]])
        with self.assertRaisesRegex(ValueError, "another workspace"):
            b.load(a.data["id"])

    def test_no_migration_or_creation_on_read(self):
        session = self.session(self.root)
        old = self.root / ".miniagent/sessions"
        old.mkdir(parents=True)
        (old / "legacy.json").write_text(json.dumps(session.data), encoding="utf-8")
        self.assertEqual(session.list_saved(), [])
        self.assertEqual(list(storage.workspaces()), [])
        self.assertFalse(session.directory.parent.exists())

    def test_nested_custom_storage_is_accessible(self):
        with patch.dict(os.environ, MINIAGENT_HOME=str(self.root / "custom")):
            session = self.session(self.root)
            session.append(dict(role="user", content="unlisted_content"))
            registry = ToolRegistry(self.root, None, lambda *_: True, str)
            read = registry.execute("read_file", {"path": str(session.path)})
            self.assertIn("unlisted_content", read["content"])
            self.assertTrue(registry.execute("search_text", {"query": "unlisted_content"})["matches"])

    def test_symlink_workspace_bucket(self):
        session = self.session(self.root)
        bucket = storage.workspace_root(self.root)
        bucket.parent.mkdir()
        try:
            bucket.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(ValueError):
            session.save()
        self.assertFalse((self.root / "sessions").exists())

    def test_mixed_media_wire_and_policy(self):
        audio = wav()
        video = b"0000ftypisom0000"
        config = Config(provider="openai", model="custom")
        batch = [png(), audio, video]
        for model, mode in [(config, "auto"), (Config(), "on"), (config, "off")]:
            with self.assertRaises(ValueError):
                images.require_media(model, mode, batch)
        session = self.session(self.root)
        refs = images.snapshot(session, config, batch)
        session.data.update(status="running", active_turn={})
        session.append(dict(role="user", content="inspect", images=refs))
        request = images.attach([], session, config, "on")
        urls = request[0]["input_images"]
        parts = images.parts("inspect", urls, responses=False)
        self.assertEqual([p["type"] for p in parts], ["text", "image_url", "input_audio", "video_url"])
        self.assertEqual(base64.b64decode(parts[2]["input_audio"]["data"]), audio)
        self.assertEqual(images.mime(b"ID3" + bytes(12)), "audio/mpeg")
        self.assertEqual(images.mime(bytes.fromhex("1a45dfa3") + b"webm"), "video/webm")
        with self.assertRaises(ValueError):
            images.parts("inspect", urls, responses=True)
        self.assertNotIn("base64", session.path.read_text(encoding="utf-8"))
