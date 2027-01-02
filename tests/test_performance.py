"""Tests for startup, model-switching, HTTP keep-alive and UI hot-path optimizations."""

from __future__ import annotations

import http.server
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import background, commands, context, input as input_mod, launcher, model_cache, skills, updates
from miniagent.api import ChatClient
from miniagent import performance
from miniagent.config import Config
from miniagent.core import Agent
from miniagent.presentation import ToolRecord
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.terminal_layout import wrap_transcript, wrap_transcript_incremental
from miniagent.transcript import TextRecord, Transcript


class _FakeUI(Transcript):
    def __init__(self, *, enhanced=True):
        self._lock = threading.RLock()
        self.events = []
        self.editor = object() if enhanced else None
        self.detailed = False
        self.redact = Redactor("secret-token-1234567890")
        self.stream_record = None
        self.summary_record = None
        self._stream_tools = False
        self._approval = None
        self._fragments_cache = None
        self._fragment_width = None
        self._fold_targets = {}
        self._group = 0
        self._job_records = {}
        self._busy = False
        self.notices = []

    def _safe(self, text):
        return self.redact(str(text))

    def _changed(self):
        self._fragments_cache = None

    def queue_update(self, record):
        self.notices.append(record.text)


class _KeepAliveServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class StartupOptimizationTests(unittest.TestCase):
    def test_launcher_version_skips_cli_import(self):
        code = (
            "import sys; from miniagent import launcher; "
            "rc = launcher.main(['--version']); "
            "assert rc == 0; "
            "assert 'miniagent.cli' not in sys.modules, 'cli imported for --version'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MiniAgent ", proc.stdout)

    def test_launcher_fast_spawn_classifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNotNone(launcher._fast_workspace([]))
            self.assertIsNotNone(launcher._fast_workspace(["--workspace", tmp, "--resume"]))
            self.assertIsNotNone(launcher._fast_workspace(["--model", "gpt-5", "--trust"]))
            self.assertIsNone(launcher._fast_workspace(["--workspace", str(Path(tmp) / "missing")]))
        self.assertIsNone(launcher._fast_workspace(["--version"]))
        self.assertIsNone(launcher._fast_workspace(["--help"]))
        self.assertIsNone(launcher._fast_workspace(["--plain"]))
        self.assertIsNone(launcher._fast_workspace(["--worker"]))
        self.assertIsNone(launcher._fast_workspace(["-p", "hi"]))
        self.assertIsNone(launcher._fast_workspace(["do something"]))
        self.assertIsNone(launcher._fast_workspace(["--list-skills"]))
        self.assertIsNone(launcher._fast_workspace(["--model"]))  # incomplete flag -> let cli error

    def test_background_launch_starts_worker_before_importing_console(self):
        order = []

        class _FakeServer:
            def close(self):
                order.append("server_close")

        class _FakeProc:
            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        class _FakeConsole:
            def __init__(self, workspace):
                order.append(("console_init", workspace))

            def serve(self, channel):
                order.append(("console_serve", channel))
                return 0

        fake_mod = SimpleNamespace(Console=_FakeConsole)
        with patch.object(background, "Listener", return_value=_FakeServer()), \
                patch.object(background, "start_worker", side_effect=lambda *a: (order.append("start_worker"), _FakeProc())[1]), \
                patch.object(background, "accept_worker", side_effect=lambda *a: (order.append("accept_worker"), "chan")[1]), \
                patch.dict(sys.modules, {"miniagent.terminal_client": fake_mod}):
            rc = background.launch([], workspace="/tmp/ws")
        self.assertEqual(rc, 0)
        self.assertLess(order.index("start_worker"), order.index(("console_init", "/tmp/ws")))
        self.assertLess(order.index(("console_init", "/tmp/ws")), order.index("accept_worker"))

    def test_default_cli_and_management_leave_rag_handlers_unloaded(self):
        code = (
            "import sys; from miniagent import cli, management, usage; "
            "management.actions(False); "
            "loaded = [name for name in sys.modules if name.startswith('miniagent.rag.')]; "
            "assert not loaded, loaded"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_ui_import_does_not_eagerly_import_updates(self):
        code = "import sys, miniagent.ui; assert 'miniagent.updates' not in sys.modules"
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_os_name_windows_avoids_platform_platform(self):
        fake_ver = SimpleNamespace(major=10, minor=0, build=26300, service_pack="")
        with patch.object(context.sys, "platform", "win32"), \
                patch.object(context.sys, "getwindowsversion", return_value=fake_ver, create=True), \
                patch("platform.platform", side_effect=AssertionError("should not call platform.platform")):
            self.assertEqual(context._os_description(), "Windows-11-10.0.26300-SP0")

    def test_fast_yaml_parses_simple_frontmatter_and_falls_back_on_complex(self):
        simple = 'name: my-skill\ndescription: "Run a test: quickly"\nmetadata:\n  author: alice\n  version: "1.0"\n'
        parsed = skills._fast_yaml(simple)
        self.assertEqual(parsed, {
            "name": "my-skill",
            "description": "Run a test: quickly",
            "metadata": {"author": "alice", "version": "1.0"},
        })
        self.assertIsNone(skills._fast_yaml("name: s\ndescription: |\n  line1\n  line2\n"))
        self.assertIsNone(skills._fast_yaml("name: s\ntags:\n  - a\n  - b\n"))
        self.assertIsNone(skills._fast_yaml("name: &a foo\nother: *a\n"))

    def test_skill_library_apply_filters_skips_disk_rescan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = root / ".agents" / "skills" / "demo"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("---\nname: demo\ndescription: Demo skill\n---\nBody\n", encoding="utf-8")
            lib = skills.SkillLibrary(root)
            self.assertEqual(len(list(lib.list("workspace"))), 1)
            with patch.object(lib, "refresh", side_effect=AssertionError("should not rescan disk")):
                lib.disabled = {"workspace:demo"}
                lib.apply_filters()
                self.assertEqual(list(lib.list("workspace")), [])
                lib.disabled = set()
                lib.apply_filters()
                self.assertEqual(len(list(lib.list("workspace"))), 1)

    def test_background_update_check_on_every_launch_and_slash_update(self):
        self.assertTrue(any(cmd.name == "update" for cmd in input_mod.COMMANDS))
        ui = _FakeUI()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "release" / ".release-sha256"
            launcher_rec = root / "release" / ".launcher-dir"
            marker.parent.mkdir(parents=True)
            marker.write_text("abc", encoding="utf-8")
            launcher_rec.write_text(str(root / "bin"), encoding="utf-8")
            fake_found = (None, {"version": "0.9.9", "size": 1024}, "0.9.9", "def", root / "bin", root / "skipped")
            with patch.object(updates, "user_directory", return_value=root), \
                    patch.object(updates, "_release_markers", return_value=(marker.parent, marker, launcher_rec)), \
                    patch.object(updates, "_probe_update", side_effect=[OSError(), None, fake_found]) as probe:
                for attempt in range(1, 4):
                    thread = updates.start_background_update_check(ui)
                    self.assertIsNotNone(thread)
                    thread.join(timeout=2)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(probe.call_count, attempt)
                self.assertEqual(len(ui.notices), 1)
                self.assertIn("/update", ui.notices[0])
                self.assertIn("0.9.9", ui.notices[0])
                self.assertFalse((root / "last-update-check").exists())

        # /update dispatches to updates.check_for_update(..., announce_current=True)
        app = SimpleNamespace(ui=ui, session=SimpleNamespace(flush=Mock()))
        with patch.object(updates, "check_for_update", return_value=False) as check:
            self.assertFalse(commands.dispatch(app, "/update"))
        check.assert_called_once_with(ui, announce_current=True)

    def test_startup_update_check_respects_interactive_mode_and_opt_out(self):
        app = SimpleNamespace(ui=_FakeUI(), args=SimpleNamespace(no_update_check=False), connected=False)
        cache = model_cache.ModelCache()
        with patch.object(updates, "start_background_update_check") as start:
            cache.start_background_tasks(app, interactive=False)
            app.args.no_update_check = True
            cache.start_background_tasks(app, interactive=True)
            start.assert_not_called()
            app.args.no_update_check = False
            cache.start_background_tasks(app, interactive=True)
            start.assert_called_once_with(app.ui)


class ModelCacheTests(unittest.TestCase):
    def test_memory_disk_cache_no_secrets_and_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = model_cache.ModelCache()
            cfg = Config(provider="openai", base_url="https://api.example.test/v1", model="gpt-5")
            secret = "sk-super-secret-api-key-1234567890"
            with patch.object(model_cache, "user_directory", return_value=root):
                cache.put(cfg, secret, ["gpt-5", "gpt-5-mini"])
                self.assertEqual(cache.get_memory(cfg, secret), ["gpt-5", "gpt-5-mini"])
                disk_file = root / "model-cache.json"
                self.assertTrue(disk_file.is_file())
                self.assertNotIn(secret, disk_file.read_text(encoding="utf-8"))
                # Fresh instance reads disk cache.
                fresh = model_cache.ModelCache()
                models, age = fresh.get_disk(cfg, secret)
                self.assertEqual(models, ["gpt-5", "gpt-5-mini"])
                self.assertIsNotNone(age)
                # Different key does not collide.
                self.assertEqual(fresh.get_disk(cfg, "sk-other-key-9999999999"), (None, None))

    def test_model_cache_refresh_respects_cache_and_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = model_cache.ModelCache()
            cfg = Config(provider="openai", base_url="https://api.example.test/v1", model="gpt-5")
            client = SimpleNamespace(list_models=Mock(return_value=["gpt-5", "gpt-5.2"]))
            ui = SimpleNamespace(editor=object(), run_action=lambda fn, **kw: fn(), notice=Mock())
            app = SimpleNamespace(
                config=cfg, ui=ui, key="sk-test-key-1234567890", connected=True,
                known_models=["gpt-5"], agent=SimpleNamespace(client=client),
                connect=lambda saved_only=False: None,
            )
            with patch.object(model_cache, "user_directory", return_value=root):
                cache.refresh(app)
                self.assertEqual(client.list_models.call_count, 1)
                self.assertIn("gpt-5.2", app.known_models)
                # Second call hits memory cache: no network call.
                cache.refresh(app)
                self.assertEqual(client.list_models.call_count, 1)
                # Forced refresh bypasses cache.
                cache.refresh(app, force=True)
                self.assertEqual(client.list_models.call_count, 2)

    def test_list_models_caps_timeout_to_10s(self):
        cfg = Config(provider="openai", base_url="https://api.example.test/v1", model="gpt-5", timeout=120)
        client = ChatClient(cfg, "sk-test-key-1234567890")
        timeouts = []

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                return b'{"data":[{"id":"gpt-5"}]}'

        def fake_open(req, timeout=None):
            timeouts.append(timeout)
            return _Resp()

        with patch.object(client._opener, "open", side_effect=fake_open):
            self.assertEqual(client.list_models(), ["gpt-5"])
        self.assertEqual(timeouts, [10])


class HotPathAndKeepAliveTests(unittest.TestCase):
    def test_agent_context_usage_caches_and_invalidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Session(tmp, "openai", "gpt-5", save=False)
            session.messages.append({"role": "user", "content": "hello"})
            client = SimpleNamespace(config=Config(provider="openai", model="gpt-5"))
            tools = SimpleNamespace(schemas=[], skills=None)
            ui = SimpleNamespace()
            agent = Agent(client, session, tools, [{"role": "system", "content": "sys"}], ui)
            with patch("miniagent.core.request_size", wraps=__import__("miniagent.budget", fromlist=["request_size"]).request_size) as spy:
                first = agent.context_usage()
                second = agent.context_usage()
                self.assertEqual(first, second)
                self.assertEqual(spy.call_count, 1)
                session.messages.append({"role": "assistant", "content": "world"})
                third = agent.context_usage()
                self.assertGreater(third[0], first[0])
                self.assertEqual(spy.call_count, 2)

    def test_transcript_caches_completed_events_across_appends(self):
        ui = _FakeUI()
        old_msg = TextRecord("Hello world\n", style="", markdown=True, body_tokens=3)
        old_tool = ToolRecord("read_file", {"path": "a.py"})
        old_tool.result = {"ok": True, "path": "a.py"}
        ui.events.extend([old_msg, old_tool])
        with patch.object(ui, "_event_parts", wraps=ui._event_parts) as spy:
            ui.fragments(width=80)
            self.assertEqual(spy.call_count, 2)
            # Appending a new event only renders the new event, reusing cached old events.
            ui._changed()
            ui.events.append(TextRecord("Second reply\n", style="", markdown=True, body_tokens=4))
            ui.fragments(width=80)
            self.assertEqual(spy.call_count, 3)
            # Adding a new secret invalidates cached events.
            ui.redact.add("another-secret-value-99999")
            ui._changed()
            ui.fragments(width=80)
            self.assertEqual(spy.call_count, 6)

    def test_selection_indexes_frozen_lines_once_and_invalidates_on_edit(self):
        from prompt_toolkit.data_structures import Point
        from miniagent.terminal_layout import TranscriptSelection
        selection = TranscriptSelection()

        def prefix(row, wrap):
            return ''

        text = '中\n' * 1000 + 'e\u0301🙂\n'
        selection.wrap(text, 10, prefix)
        self.assertEqual(selection.offset(Point(10, 1000)), len(text) - 1)
        self.assertEqual(selection.offset(Point(-1, 1000)), 2000)
        self.assertEqual(selection.offset(Point(0, 3000)), len(text))
        self.assertEqual(selection.offset(Point(-2, -1)), 0)
        selection.state.update(start=len(text), end=2000)
        self.assertEqual(selection.copy(), 'e\u0301🙂\n')
        selection.clear()
        self.assertFalse(selection.held())
        selection.wrap('new\nline', 10, prefix)
        self.assertEqual(selection.offset(Point(2, 1)), 6)

    def test_wrap_transcript_incremental_matches_full_wrap(self):
        def prefix(y, wrap):
            return "  " if (y % 3 == 0 or wrap) else ""

        base = "\n".join(f"line {i}: " + ("中文abc" * (i % 7 + 1)) for i in range(40))
        rows1, starts1, state = wrap_transcript_incremental(base, 24, prefix)
        self.assertEqual((rows1, starts1), wrap_transcript(base, 24, prefix))

        # Streaming append to last line + new lines.
        appended = base + " extra streaming text\nnew tail line 1234567890abcdef"
        rows2, starts2, state = wrap_transcript_incremental(appended, 24, prefix, state)
        self.assertEqual((rows2, starts2), wrap_transcript(appended, 24, prefix))

        # Middle edit (e.g. toggling a fold).
        lines = appended.split("\n")
        lines[10] = "expanded middle line with lots of extra content to wrap across multiple rows"
        edited = "\n".join(lines)
        rows3, starts3, state = wrap_transcript_incremental(edited, 24, prefix, state)
        self.assertEqual((rows3, starts3), wrap_transcript(edited, 24, prefix))

        # Width change invalidates cleanly.
        rows4, starts4, state = wrap_transcript_incremental(edited, 18, prefix, state)
        self.assertEqual((rows4, starts4), wrap_transcript(edited, 18, prefix))

    def test_http_keepalive_reuse_handoff_and_stale_recovery(self):
        peers = []
        close_next = threading.Event()
        closed = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                # Decide before sending the response. The client may have already
                # started its next request by the time wfile.write returns.
                close = close_next.is_set()
                peers.append(self.client_address)
                body = b'{"data":[{"id":"m1"}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)
                if close:
                    close_next.clear()
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_WR)
                    closed.set()

            def do_POST(self):
                peers.append(self.client_address)
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                chunk1 = (
                    b'data: {"choices":[{"delta":{"content":"[final_answer]\\nhi"},'
                    b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(f"{len(chunk1):x}\r\n".encode() + chunk1 + b"\r\n0\r\n\r\n")
                self.wfile.flush()

        server = _KeepAliveServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            cfg1 = Config(provider="openai", base_url=f"http://127.0.0.1:{port}/v1", model="m1",
                          api_mode="chat", max_retries=0)
            cfg2 = Config(provider="openai", base_url=f"http://127.0.0.1:{port}/v1", model="m2",
                          api_mode="chat", max_retries=0)
            c1 = ChatClient(cfg1, "sk-test-key-1234567890")
            c2 = ChatClient(cfg2, "sk-test-key-1234567890")
            try:
                # Two GET /models requests reuse the same TCP connection.
                self.assertEqual(c1.list_models(), ["m1"])
                self.assertEqual(c1.list_models(), ["m1"])
                self.assertEqual(peers[0], peers[1])

                # Chunked SSE POST reuses that exact same TCP connection.
                session = SimpleNamespace(data={}, messages=[])
                res = performance.complete(session, c1, 'work', [{"role": "user", "content": "hi"}], stream=True)
                row, = session.data['request_metrics']['0']
                performance.validate_rows([row])
                self.assertNotIn('connect_ms', row)
                for key in ('send_ms', 'headers_ms'):
                    self.assertLessEqual(row[key], row['request_ms'])
                self.assertEqual(res["choices"][0]["message"]["content"], "hi")
                self.assertEqual(peers[0], peers[2])

                # Handoff to a new client for another model on the same endpoint reuses the socket!
                c1.handoff_pool(c2)
                self.assertIsNone(c1._pool)
                self.assertEqual(c2.list_models(), ["m1"])
                self.assertEqual(peers[0], peers[3])

                # Stale server-side close is transparently recovered on next request.
                close_next.set()
                self.assertEqual(c2.list_models(), ["m1"])
                self.assertTrue(closed.wait(3), "server did not close the stale connection")
                self.assertEqual(peers[3], peers[4])
                self.assertEqual(c2.list_models(), ["m1"])
                self.assertNotEqual(peers[4], peers[5])
            finally:
                c1.close()
                c2.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
