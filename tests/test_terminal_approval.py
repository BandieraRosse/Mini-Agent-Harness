"""Exercise keyboard input against the actual prompt_toolkit applications."""
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from tests.terminal_case import LiveTerminalCase


class TerminalApprovalTests(LiveTerminalCase):
    def test_approval_accept_and_decline_survive_live_detail_toggle(self):
        for answer, expected in [("y", True), ("n", False)]:
            with self.subTest(answer=answer), self.terminal() as env:
                ready, expanded = threading.Event(), threading.Event()
                diff = "--- a/中文.py\n+++ b/中文.py\n@@ -1 +1 @@\n-old\n+new\n"
                frames = []

                def rendered(app, text):
                    frames.append(text)
                    if env.ui._approval is not None and "允许执行" in text:
                        (expanded if env.ui.detailed else ready).set()
                self.observe(env.ui, rendered)

                def action():
                    env.ui.tool("replace_text", {"path": "中文.py", "old_text": "old", "new_text": "new"})
                    allowed = env.ui.approve("file", diff)
                    env.ui.result({"ok": allowed, "error": "declined"} if not allowed else {"ok": True})
                    return allowed

                def keys():
                    self.wait(ready)
                    env.pipe.send_text("\x14")
                    self.wait(expanded)
                    env.pipe.send_text(answer)
                env.send(keys)
                self.assertEqual(env.ui.run_action(action), expected)
                self.assertIsNone(env.ui._approval)
                self.assertTrue(any("+new" in frame and "允许执行" in frame for frame in frames))

    def test_ctrl_c_releases_pending_approval_without_performing_operation(self):
        with self.terminal() as env:
            ready = threading.Event()
            performed = []
            self.observe(env.ui, lambda app, text: ready.set() if "允许执行" in text else None)

            def action():
                env.ui.tool("create_file", {"path": "new.py", "content": "new"})
                if env.ui.approve("file", "+new"):
                    performed.append("write")

            def keys():
                self.wait(ready)
                env.pipe.send_text("\x03y\r")
            env.send(keys)
            with self.assertRaises(KeyboardInterrupt):
                env.ui.run_action(action)
            self.assertEqual(performed, [])
            self.assertIsNone(env.ui._approval)
            self.assertTrue(env.ui._app.is_running)

    def test_secret_input_is_masked_and_never_saved_to_history_or_transcript(self):
        with self.terminal() as env:
            secret = 'test-private-key-123'
            shown = threading.Event()
            frames = []

            def rendered(app, text):
                screen = app.renderer._last_screen
                if screen is None:
                    return
                frame = '\n'.join(''.join(cell.char for _, cell in sorted(row.items()))
                                  for _, row in sorted(screen.data_buffer.items()))
                frames.append(frame)
                if env.ui.editor.default_buffer.text == secret and '*' * len(secret) in frame:
                    shown.set()
            self.observe(env.ui, rendered)

            def keys():
                env.pipe.send_text(secret)
                self.wait(shown)
                env.pipe.send_text('\r')
            env.send(keys)
            self.assertEqual(env.ui.ask('API key', secret=True), secret)
            self.assertTrue(shown.is_set())
            self.assertTrue(any('API key › ' in frame and '*' * len(secret) in frame
                                for frame in frames))
            self.assertNotIn(secret, '\n'.join(frames))
            self.assertEqual(list(env.ui.editor.history.get_strings()), [])
            self.assertEqual(env.ui.events, [])
            self.assertEqual(env.ui.editor.default_buffer.text, '')

    def test_configuration_accepts_line_feed_and_bracketed_key_paste(self):
        with self.terminal() as env:
            secret = 'test-pasted-key-456'
            ready, pasted = threading.Event(), threading.Event()
            address_ready = threading.Event()

            def rendered(app, text):
                request = env.ui._request
                if request and request.get('secret'):
                    ready.set()
                    if env.ui.editor.default_buffer.text.strip() == secret:
                        pasted.set()
                elif request and request.get('label') == 'GPT API 地址':
                    address_ready.set()
            self.observe(env.ui, rendered)

            def keys():
                self.wait(ready)
                env.pipe.send_text('\x1b[200~' + secret + '\r\n\x1b[201~')
                self.wait(pasted)
                env.pipe.send_text('\n')
                self.wait(address_ready)
                env.pipe.send_text('https://example.com/v1\n')
            env.send(keys)
            self.assertEqual(env.ui.ask('API key', secret=True), secret)
            self.assertEqual(list(env.ui.editor.history.get_strings()), [])
            self.assertEqual(env.ui.events, [])
            self.assertEqual(env.ui.ask('GPT API 地址'), 'https://example.com/v1')

    def test_first_time_credentials_can_be_entered_saved_and_reloaded(self):
        from miniagent.config import Config, key_path, load_api_key
        from miniagent.settings import credentials

        with tempfile.TemporaryDirectory() as directory, self.terminal() as env:
            root = Path(directory)
            config = Config(provider='openai', base_url='https://example.com/v1')
            secret = 'test-first-machine-key'
            input_ready, save_ready = threading.Event(), threading.Event()

            def rendered(app, text):
                request = env.ui._request
                if request and request['kind'] == 'ask' and request.get('secret'):
                    input_ready.set()
                elif request and request['kind'] == 'choose':
                    save_ready.set()
            self.observe(env.ui, rendered)

            def keys():
                self.wait(input_ready)
                env.pipe.send_text(secret + '\r')
                self.wait(save_ready)
                env.pipe.send_text('\x1b[B\r' if persist else '\r')

            with patch('miniagent.config.user_directory', return_value=root / 'profile'):
                for persist in (False, True):
                    input_ready.clear()
                    save_ready.clear()
                    self.assertFalse(key_path(config).exists())
                    env.send(keys)
                    self.assertEqual(credentials(env.ui, config, root, env.ui.redact), secret)
                    self.assertEqual(key_path(config).exists(), persist)
                self.assertEqual(load_api_key(config, root), secret)
                self.assertEqual(key_path(config).read_text(encoding='utf-8'), secret + '\n')
            self.assertEqual(list(env.ui.editor.history.get_strings()), [])
            self.assertEqual(env.ui.events, [])
            self.assertEqual(env.ui.editor.default_buffer.text, '')
