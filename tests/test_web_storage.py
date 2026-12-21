"""Storage and browser boundaries, with no network or real model."""
import base64
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
from unittest.mock import patch

from miniagent import images, storage
from miniagent.cli import parse_options
from miniagent.config import Config
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from miniagent.web import BrowserUI, Workspace
from tests.storage_case import StorageCase
from tests.test_images import png


class WorkspaceTests(StorageCase):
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
        audio = b"RIFF0000WAVEfmt "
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

    def test_browser_resume_changes_model_and_drops_previous_provider_key(self):
        saved = self.session(self.root)
        saved.append(dict(role="user", content="work"))
        saved.close()
        with patch("miniagent.cli.load_saved_api_key", side_effect=["first-key", None]) as keys:
            web = Workspace(parse_options(["-C", str(self.root), "--provider", "deepseek", "--no-save"]))
            self.addCleanup(web.close)
            web.app.load(saved.data["id"])
        self.assertEqual(keys.call_args.args[0].provider, "openai")
        self.assertFalse(keys.call_args.kwargs["import_legacy"])
        self.assertFalse(web.app.connected)
        self.assertIsNone(web.app.key)
        self.assertEqual(web.app.agent.client.config.model, "test")

    def test_browser_local_controls_without_credentials(self):
        with patch("miniagent.cli.load_saved_api_key", return_value=None):
            web = Workspace(parse_options(["-C", str(self.root), "--no-save"]))
        self.addCleanup(web.close)
        state = web.state(None)
        self.assertEqual(state["permission"], "ask")
        self.assertIn(state["search"], ("auto", "native", "bing", "exa", None))
        self.assertEqual(web.state(state["revision"]), {})
        for text in ["/permissions trust", "/provider", "/settings", "/resume", "/resume manage", "send"]:
            with self.assertRaises(ValueError):
                web.request("/run", dict(session=state["session"], text=text))
        with self.assertRaises(ValueError):
            web.request("/run", dict(session="other", text="/new"))
        card = web.request("/run", dict(session=state["session"], text="/status"))["statusCard"]
        self.assertFalse(web.busy)
        self.assertIn(str(self.root), card)
        self.assertIn("其中压缩请求", card)
        self.assertNotIn("模型:", card)
        self.assertNotIn("权限:", card)
        self.assertNotIn("上下文 ≈", card)
        self.assertEqual(set(state["shortcuts"]), {"/status", "/usage", "/compact", "/skills"})
        self.assertEqual(web.state(None)["events"], state["events"])
        card = web.request("/run", dict(session=state["session"], text="/usage budget"))
        self.assertIn("其余固定请求", card["statusCard"])
        self.assertEqual(web.state(None)["events"], state["events"])
        self.assertFalse(storage.workspace_root(self.root).exists())

    def test_browser_profile_effort_and_tools_after_resume(self):
        with (patch("miniagent.config.user_directory", return_value=self.root / "config"),
              patch("miniagent.cli.load_saved_api_key", return_value=None)):
            web = Workspace(parse_options(["-C", str(self.root), "--trust", "--search"]))
        self.addCleanup(web.close)

        def run(text):
            web.request("/run", dict(session=web.meta["session"], text=text))
            web.worker.join(5)
            self.assertFalse(web.busy)
            return web.state(None)

        web.app.change_model("target low")
        web.app.change_model("previous high")
        run("/agent create review description prompt target read_file")
        state = run("/agent use review")
        self.assertEqual((state["agent"], state["model"], state["effort"]), ("review", "target", "low"))
        self.assertFalse(web.app.session.path.exists())
        web.app.session.append(dict(role="user", content="review this"))
        run("/api responses")
        run("/search native")
        self.assertIsNone(run("/new")["agent"])
        web.app.change_model("previous")
        restored = run("/resume " + state["session"])
        self.assertEqual((restored["agent"], restored["effort"], restored["search"]), ("review", "low", "native"))
        self.assertEqual(web.app.agent.client.config.api_mode, "responses")
        self.assertEqual(web.app.agent.fixed[-1]["content"], "prompt")
        tools = web.app.agent.tools
        self.assertEqual([item["function"]["name"] for item in tools.schemas], ["read_file"])
        self.assertEqual(tools.execute("web_search", {"query": "test"})["error_code"], "PERMISSION_DENIED")

    def test_approval_bound_to_one_request(self):
        ui = BrowserUI("ask")
        ready = threading.Event()
        ui.redact.add("secret")
        answers = []
        with patch.object(ui, "_changed", side_effect=ready.set):
            worker = threading.Thread(target=lambda: answers.append(ui.approve("shell", "test secret")), daemon=True)
            worker.start()
            self.assertTrue(ready.wait(2))
            with self.assertRaises(ValueError):
                ui.decide({"allow": True})
            approval = ui.transcript()["approval"]
            self.assertNotIn("secret", approval["details"])
            ui.decide(dict(id=approval["id"], allow=False))
            worker.join(2)
            self.assertEqual(answers, [False])
            with self.assertRaises(ValueError):
                ui.decide(dict(id=approval["id"], allow=True))
