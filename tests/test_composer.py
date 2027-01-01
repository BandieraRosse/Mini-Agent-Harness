"""Tests for composer selection copy, large paste placeholders, visual Up/Down jump,
user message default-expanded folding, input background, and delayed follow-up queue."""

import contextlib
import importlib.util
import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from miniagent.composer import (
    FOLLOWUP_DELAY_SECONDS,
    LARGE_PASTE_THRESHOLD,
    PasteStore,
    move_visual_vertical,
    pending_preview_fragments,
    visual_lines,
)
from miniagent.core import Agent
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.ui import STYLES, Terminal


class PasteStoreAndVisualJumpTests(unittest.TestCase):
    def test_input_style_matches_user_gray_background(self):
        self.assertEqual(STYLES["input"], STYLES["user"])
        self.assertIn("bg:#34373d", STYLES["input"])
        self.assertIn("bg:#34373d", STYLES["input.paste"])

    def test_large_paste_placeholder_numbering_prune_and_single_pass_expand(self):
        store = PasteStore(threshold=10)
        self.assertEqual(store.insert("short\r\ntext"), "short\ntext")
        self.assertEqual(store.entries, {})

        first_body = "a" * 12
        second_body = "b" * 12
        p1 = store.insert(first_body)
        p2 = store.insert(second_body)
        self.assertEqual(p1, "[Pasted Content 12 chars]")
        self.assertEqual(p2, "[Pasted Content 12 chars] #2")
        self.assertEqual(store.expand(f"pre {p1} mid {p2} post"), f"pre {first_body} mid {second_body} post")

        # Single-pass expansion must not expand literal placeholder text inside pasted content.
        tricky = f"literal {p1} payload"
        p3 = store.insert(tricky)
        self.assertEqual(store.expand(p3), tricky)

        # Pruning deleted placeholders lets subsequent pastes reuse the base name.
        store.prune("")
        self.assertEqual(store.entries, {})
        self.assertEqual(store.insert("c" * 12), "[Pasted Content 12 chars]")

    def test_visual_lines_and_vertical_jump_across_wrapped_and_cjk_text(self):
        # Width 10, first line prefix ' › ' (width 3): line 0 holds 7 ASCII chars, line 1 holds 10, line 2 holds rest.
        text = "0123456abcdefghijXYZ"
        lines = visual_lines(text, width=10, first_prefix=3)
        self.assertEqual([text[s:e] for s, e, _ in lines], ["0123456", "abcdefghij", "XYZ"])

        # From middle of visual line 2 ('Y', index 18, col 1), Up lands on visual line 1 col 1 ('b', index 8).
        pos, col = move_visual_vertical(text, 18, -1, width=10, first_prefix=3)
        self.assertEqual((pos, col), (8, 1))
        # Up again lands on visual line 0 at col 1 -> clamped to start of line 0 (index 0, since prefix is 3).
        pos, col = move_visual_vertical(text, pos, -1, width=10, first_prefix=3, preferred_col=col)
        self.assertEqual(pos, 0)
        # Already at index 0: no further movement.
        pos, col = move_visual_vertical(text, 0, -1, width=10, first_prefix=3)
        self.assertIsNone(pos)

        # From index 4 ('4' on line 0, col 7), Down moves to line 1 col 7 ('h', index 14),
        # then Down moves to line 2 clamped to end (index 20).
        pos, col = move_visual_vertical(text, 4, 1, width=10, first_prefix=3)
        self.assertEqual((pos, col), (14, 7))
        pos, col = move_visual_vertical(text, pos, 1, width=10, first_prefix=3, preferred_col=col)
        self.assertEqual(pos, len(text))
        # Already at end: no further movement.
        self.assertEqual(move_visual_vertical(text, len(text), 1, width=10, first_prefix=3), (None, None))

        # Edge jump: on first visual line with cursor > 0, Up jumps to 0; on last visual line < len, Down jumps to end.
        self.assertEqual(move_visual_vertical("hello world", 5, -1, width=40, first_prefix=3), (0, None))
        self.assertEqual(move_visual_vertical("hello world", 5, 1, width=40, first_prefix=3), (11, None))

    def test_user_message_default_expanded_and_collapsible_for_multiline_and_long_single_line(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()

        multiline = "\n".join(f"line-{i}" for i in range(12))
        single_long = "Z" * 1200
        ui.user(multiline)
        ui.user(single_long)

        # Both long inputs are expanded by default and show the collapse link.
        rec_multi, rec_single = ui.events
        self.assertTrue(rec_multi.expanded)
        self.assertTrue(rec_single.expanded)
        shown = "".join(text for _, text in ui.fragments(width=80))
        self.assertIn("line-11", shown)
        self.assertIn(single_long, shown)
        self.assertEqual(shown.count("▴ 收起"), 2)

        # Toggling collapses each cleanly without negative counts.
        ui.toggle_record(rec_multi)
        ui.toggle_record(rec_single)
        collapsed = "".join(text for _, text in ui.fragments(width=80))
        self.assertIn("line-0", collapsed)
        self.assertNotIn("line-11", collapsed)
        self.assertIn("9 行已折叠", collapsed)
        self.assertNotIn(single_long, collapsed)
        self.assertIn("已折叠（共 1,200 字符）", collapsed)

        # Restore preserves default-expanded behavior too.
        ui.restore([{"role": "user", "content": multiline}, {"role": "user", "content": single_long}])
        self.assertTrue(all(ev.expanded for ev in ui.events))
        restored = "".join(text for _, text in ui.fragments(width=80))
        self.assertIn("line-11", restored)
        self.assertIn(single_long, restored)

    def test_pending_queue_default_delay_blocks_and_allows_withdraw_or_cancel(self):
        ui = Terminal(Redactor(), plain=True)
        self.assertEqual(ui._pending_queue.delay, FOLLOWUP_DELAY_SECONDS)

        # Blocking waits out the remaining delay, then delivers the queued input.
        ui._pending_queue.enqueue("follow-up", delay=0.25)
        self.assertFalse(ui.has_ready_pending_inputs())
        started = time.monotonic()
        taken = ui.take_ready_pending_inputs()
        elapsed = time.monotonic() - started
        self.assertEqual(taken, ["follow-up"])
        self.assertGreaterEqual(elapsed, 0.2)

        # Withdrawing during the delay unblocks immediately and returns nothing.
        ui._busy = ui._accept_followups = True
        ui._pending_queue.enqueue("mistake", delay=2.0)
        result = []

        def worker():
            result.append(ui.take_ready_pending_inputs())

        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.05)

        class FakeBuf:
            text = ""
            complete_state = None

            def insert_text(self, value):
                self.text += value

        buf = FakeBuf()
        started = time.monotonic()
        self.assertTrue(ui.withdraw_pending_input(buf))
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(buf.text, "mistake")
        self.assertEqual(result, [[]])

    def test_compaction_followup_reserves_immediately_and_reaches_same_request(self):
        from tests.test_core import ScriptedClient, completion
        with tempfile.TemporaryDirectory() as directory:
            ui = Terminal(Redactor(), plain=True)
            session = Session(Path(directory), "openai", "fake", save=False)
            tools = SimpleNamespace(schemas=[], process_manager=None)
            client = ScriptedClient([completion("done")])
            agent = Agent(client, session, tools, [], ui)

            def compact(*args):
                ui._pending_queue.enqueue("压缩期间补充", delay=0.1)
                self.assertTrue(agent._has_followup())
                self.assertFalse(ui.has_ready_pending_inputs())
                return True

            with (patch.object(agent, "compaction_threshold", return_value=0),
                  patch.object(agent, "_compact_tokens", compact), contextlib.redirect_stdout(io.StringIO())):
                self.assertTrue(agent.run("start"))
            self.assertEqual(client.requests[0]["messages"][-1], {"role": "user", "content": "压缩期间补充"})

    def test_agent_inserts_delayed_followup_after_tool_call(self):
        from tests.test_core import ScriptedClient, call, completion

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ui = Terminal(Redactor(), plain=True)
            ui._pending_queue.delay = 0.25
            session = Session(root, "openai", "fake", save=False)
            queued_at = []

            def execute(name, arguments):
                queued_at.append(time.monotonic())
                ui._pending_queue.enqueue("补充检查一下日志")
                return {"ok": True, "entries": []}

            tools = SimpleNamespace(schemas=[], parallel_safe=(), execute=execute, process_manager=None)
            client = ScriptedClient([
                completion(None, [call("c1", '{"path":"."}', "list_directory")]),
                completion("done after followup"),
            ])
            request_times = []
            orig_complete = client.complete

            def wrapped_complete(*args, **kwargs):
                request_times.append(time.monotonic())
                return orig_complete(*args, **kwargs)

            client.complete = wrapped_complete

            agent = Agent(client, session, tools, [], ui)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(agent.run("start"))
            self.assertEqual(len(client.requests), 2)
            # Second model request waited for the follow-up grace delay.
            self.assertGreaterEqual(request_times[1] - queued_at[0], 0.2)
            # Follow-up message was inserted right after the tool result.
            messages = client.requests[1]["messages"]
            self.assertEqual(messages[-2]["role"], "tool")
            self.assertEqual(messages[-1], {"role": "user", "content": "补充检查一下日志"})


@unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
class LiveComposerTests(unittest.TestCase):
    def _terminal(self):
        from tests.terminal_case import LiveTerminalCase
        return LiveTerminalCase().terminal()

    def _observe(self, terminal, callback):
        return LiveTerminalTests_observe(terminal, callback)

    def _wait(self, event):
        self.assertTrue(event.wait(3), "expected terminal state was not reached")

    def test_composer_mouse_and_shift_selection_ctrl_c_copies_without_clearing_draft(self):
        with self._terminal() as env:
            ui = env.ui
            typed, mouse_selected, copied_mouse, shift_selected, copied_shift = [threading.Event() for _ in range(5)]
            captured = []

            def rendered(app, text):
                buf = ui._input_buffer
                if buf.text == "hello 中文 world":
                    typed.set()
                if buf.selection_state is not None and not mouse_selected.is_set():
                    mouse_selected.set()
                if len(captured) == 1 and buf.selection_state is None:
                    copied_mouse.set()
                if copied_mouse.is_set() and buf.selection_state is not None:
                    shift_selected.set()
                if len(captured) == 2 and buf.selection_state is None:
                    copied_shift.set()

            self._observe(ui, rendered)

            def keys():
                self._wait(ui._ui_ready)
                env.pipe.send_text("hello 中文 world")
                self._wait(typed)
                app = ui._app
                pos = app.renderer._last_screen.visible_windows_to_write_positions[app.composer_window]
                # Prompt prefix ' › ' is 3 columns; 'hello' is at columns [3..8).
                x1, x2, y = pos.xpos + 4, pos.xpos + 9, pos.ypos + 1
                env.pipe.send_text(f"\x1b[<0;{x1};{y}M\x1b[<32;{x2};{y}M\x1b[<0;{x2};{y}m")
                self._wait(mouse_selected)
                env.pipe.send_text("\x03")
                self._wait(copied_mouse)
                # Draft must stay intact! Now select last 5 chars ('world') with Shift+Left and Ctrl+C.
                env.pipe.send_text("\x1b[F" + "\x1b[1;2D" * 5)
                self._wait(shift_selected)
                env.pipe.send_text("\x03")
                self._wait(copied_shift)
                env.pipe.send_text("\r")

            with patch("miniagent.clipboard.copy_text", side_effect=lambda t, o: captured.append(t)):
                env.send(keys)
                self.assertEqual(ui.read(), "hello 中文 world")
            self.assertEqual(captured, ["hello", "world"])

    def test_ime_punctuation_and_real_pastes_in_one_draft(self):
        with self._terminal() as env:
            long_text = '甲' * (LARGE_PASTE_THRESHOLD + 1)
            multiline = '一，\r\n二。'
            commits = ['，', '。', '？！', '……', '——', '「输入」']
            stored = []
            insert = PasteStore.insert

            def record(store, text, **options):
                stored.append(text)
                return insert(store, text, **options)

            def keys():
                self._wait(env.ui._ui_ready)
                env.pipe.send_text('你好，')
                for text in [long_text, *commits, multiline]:
                    env.pipe.send_text(f'\x1b[200~{text}\x1b[201~')
                env.pipe.send_text('好！\r')

            with patch.object(PasteStore, 'insert', record):
                env.send(keys)
                self.assertEqual(env.ui.read(), '你好，' + long_text + ''.join(commits) + '一，\n二。好！')
            self.assertEqual(stored, [long_text, multiline])

    def test_large_bracketed_paste_collapses_copies_expanded_and_submits_full_text(self):
        payload = "A" * (LARGE_PASTE_THRESHOLD + 25)
        placeholder = f"[Pasted Content {len(payload)} chars]"
        with self._terminal() as env:
            ui = env.ui
            pasted, selected, copied = [threading.Event() for _ in range(3)]
            captured = []

            def rendered(app, text):
                buf = ui._input_buffer
                if buf.text == f"prefix {placeholder}":
                    pasted.set()
                if pasted.is_set() and buf.selection_state is not None:
                    selected.set()
                if captured and buf.selection_state is None:
                    copied.set()

            self._observe(ui, rendered)

            def keys():
                self._wait(ui._ui_ready)
                env.pipe.send_text(f"prefix \x1b[200~{payload}\x1b[201~")
                self._wait(pasted)
                # Select the placeholder via Shift+Home then Ctrl+C -> copies expanded text!
                env.pipe.send_text("\x1b[1;2H")
                self._wait(selected)
                env.pipe.send_text("\x03")
                self._wait(copied)
                # Submit expands placeholder into full text.
                env.pipe.send_text("\r")

            with patch("miniagent.clipboard.copy_text", side_effect=lambda t, o: captured.append(t)):
                env.send(keys)
                submitted = ui.read()
            self.assertEqual(submitted, f"prefix {payload}")
            self.assertEqual(captured, [f"prefix {payload}"])

    def test_large_paste_atomic_backspace_removes_entire_placeholder(self):
        payload = "X" * (LARGE_PASTE_THRESHOLD + 5)
        placeholder = f"[Pasted Content {len(payload)} chars]"
        with self._terminal() as env:
            ui = env.ui
            pasted, deleted = threading.Event(), threading.Event()

            def rendered(app, text):
                if ui._input_buffer.text == f"hi {placeholder}":
                    pasted.set()
                if pasted.is_set() and ui._input_buffer.text == "hi ":
                    deleted.set()

            self._observe(ui, rendered)

            def keys():
                self._wait(ui._ui_ready)
                env.pipe.send_text(f"hi \x1b[200~{payload}\x1b[201~")
                self._wait(pasted)
                env.pipe.send_text("\x7f")
                self._wait(deleted)
                env.pipe.send_text("\r")

            env.send(keys)
            self.assertEqual(ui.read(), "hi")
            self.assertEqual(ui._paste_store.entries, {})

    def test_up_down_arrows_jump_wrapped_visual_lines_in_composer(self):
        from prompt_toolkit.data_structures import Size

        with self._terminal() as env:
            ui = env.ui
            ui.editor.app.output.get_size = lambda: Size(rows=24, columns=24)
            # Composer inside Frame has inner width ~22; first line prefix ' › ' takes 3 -> ~19 chars on line 0.
            long_line = "a" * 19 + "b" * 22 + "c" * 10
            typed, moved_up1, moved_up2, jumped_start, jumped_end = [threading.Event() for _ in range(5)]
            positions = {}

            def rendered(app, text):
                buf = ui._input_buffer
                if buf.text != long_line:
                    return
                pos = buf.cursor_position
                if pos == len(long_line) and not typed.is_set():
                    typed.set()
                elif typed.is_set() and not moved_up1.is_set() and 19 <= pos < 41:
                    positions["up1"] = pos
                    moved_up1.set()
                elif moved_up1.is_set() and not moved_up2.is_set() and 0 < pos < 19:
                    positions["up2"] = pos
                    moved_up2.set()
                elif moved_up2.is_set() and not jumped_start.is_set() and pos == 0:
                    jumped_start.set()
                elif jumped_start.is_set() and pos == len(long_line):
                    jumped_end.set()

            self._observe(ui, rendered)

            def keys():
                self._wait(ui._ui_ready)
                env.pipe.send_text(long_line)
                self._wait(typed)
                env.pipe.send_text("\x1b[A")
                self._wait(moved_up1)
                env.pipe.send_text("\x1b[A")
                self._wait(moved_up2)
                env.pipe.send_text("\x1b[A")
                self._wait(jumped_start)
                env.pipe.send_text("\x1b[B\x1b[B\x1b[B")
                self._wait(jumped_end)
                env.pipe.send_text("\r")

            env.send(keys)
            self.assertEqual(ui.read(), long_line)
            self.assertGreater(positions["up1"], positions["up2"])

    def test_pending_preview_banner_shows_above_composer_and_shift_left_withdraws(self):
        payload = "P" * (LARGE_PASTE_THRESHOLD + 10)
        placeholder = f"[Pasted Content {len(payload)} chars]"
        with self._terminal() as env:
            ui = env.ui
            banner_shown, withdrawn = threading.Event(), threading.Event()
            release = threading.Event()
            env.releases.append(release)

            def rendered(app, text):
                screen = app.renderer.last_rendered_screen
                if screen is None:
                    return
                rows = ["".join(cell.char for _, cell in sorted(row.items()))
                        for _, row in sorted(screen.data_buffer.items())]
                full_screen = "\n".join(rows)
                if "等待发送" in full_screen and placeholder in full_screen:
                    banner_shown.set()
                if banner_shown.is_set() and ui._input_buffer.text == f"check {placeholder}" and not ui.has_pending_inputs():
                    withdrawn.set()

            self._observe(ui, rendered)

            def keys():
                self._wait(ui._ui_ready)
                env.pipe.send_text(f"check \x1b[200~{payload}\x1b[201~\r")
                self._wait(banner_shown)
                env.pipe.send_text("\x1b[1;2D")
                self._wait(withdrawn)
                release.set()

            env.send(keys)
            ui.run_action(lambda: self._wait(release), allow_input=True)
            # Withdrawn draft preserved the placeholder and its backing paste entry.
            self.assertEqual(ui._input_buffer.text, f"check {placeholder}")
            self.assertEqual(ui.expand_draft(ui._input_buffer.text), f"check {payload}")
            self.assertEqual(pending_preview_fragments(ui, 80), [])

    def test_click_long_user_message_collapses_and_expands_from_default_expanded(self):
        with self._terminal() as env:
            ui = env.ui
            ui.user("\n".join(f"user-line-{i}" for i in range(12)))
            ready, collapsed, expanded = [threading.Event() for _ in range(3)]

            def rendered(app, text):
                if "user-line-11" in text and "▴ 收起" in text and not ready.is_set():
                    ready.set()
                elif ready.is_set() and "9 行已折叠" in text and "user-line-11" not in text:
                    collapsed.set()
                elif collapsed.is_set() and "user-line-11" in text and "▴ 收起" in text:
                    expanded.set()

            def click(needle):
                app = ui._app
                lines = app.transcript_selection["text"].splitlines()
                row = next(i for i, line in enumerate(lines) if needle in line)
                y, x = app.transcript_window.render_info._rowcol_to_yx[row, lines[row].index(needle)]
                env.pipe.send_text(f"\x1b[<0;{x + 1};{y + 1}M\x1b[<0;{x + 1};{y + 1}m")

            def keys():
                self._wait(ready)
                click("收起")
                self._wait(collapsed)
                click("已折叠")
                self._wait(expanded)
                env.pipe.send_text("ok\r")

            self._observe(ui, rendered)
            env.send(keys)
            self.assertEqual(ui.read(), "ok")

    def test_secret_prompt_selection_ctrl_c_does_not_copy_secret(self):
        with self._terminal() as env:
            ui = env.ui
            typed, selected, cleared = [threading.Event() for _ in range(3)]
            captured = []

            def rendered(app, text):
                buf = ui._input_buffer
                if ui._request and ui._request.get("secret"):
                    if buf.text == "top-secret":
                        typed.set()
                    if typed.is_set() and buf.selection_state is not None:
                        selected.set()
                    if selected.is_set() and buf.selection_state is None:
                        cleared.set()

            self._observe(ui, rendered)

            def keys():
                self._wait(ui._ui_ready)
                env.pipe.send_text("top-secret")
                self._wait(typed)
                env.pipe.send_text("\x1b[1;2H")
                self._wait(selected)
                env.pipe.send_text("\x03")
                self._wait(cleared)
                env.pipe.send_text("\r")

            with patch("miniagent.clipboard.copy_text", side_effect=lambda t, o: captured.append(t)):
                env.send(keys)
                self.assertEqual(ui.ask("API key", secret=True), "top-secret")
            self.assertEqual(captured, [])


def LiveTerminalTests_observe(terminal, callback):
    original = terminal._make_app

    def make_app(*args, **kwargs):
        app = original(*args, **kwargs)

        def after_render(sender):
            content = sender.transcript_window.render_info.ui_content
            text = "\n".join("".join(part[1] for part in content.get_line(index))
                             for index in range(content.line_count))
            callback(sender, text)

        app.after_render += after_render
        return app

    terminal._make_app = make_app


if __name__ == "__main__":
    unittest.main()
