"""Exercise keyboard input against the actual prompt_toolkit applications."""
import contextlib
import importlib.util
import io
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from miniagent.security import Redactor
from miniagent.ui import Terminal


@unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
class LiveTerminalCase(unittest.TestCase):
    @contextlib.contextmanager
    def terminal(self, timeout=6):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        # asyncio logs callback failures without propagating them to unittest.
        with (
            self.assertNoLogs("asyncio", level="ERROR"),
            create_pipe_input() as pipe,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            def factory(**kwargs):
                return PromptSession(input=pipe, output=DummyOutput(), **kwargs)

            with patch("sys.stdin.isatty", return_value=True), patch("prompt_toolkit.PromptSession", side_effect=factory):
                terminal = Terminal(Redactor(), approval='ask')
            senders, failures, releases = [], [], []
            expired = threading.Event()

            def release_waiters():
                for event in releases:
                    event.set()

            def unblock():
                release_waiters()
                pipe.close()

            def expire():
                expired.set()
                unblock()

            def send(function):
                def execute():
                    try:
                        function()
                    except BaseException as error:
                        failures.append(error)
                        unblock()
                thread = threading.Thread(target=execute, daemon=True)
                senders.append(thread)
                thread.start()

            timer = threading.Timer(timeout, expire)
            timer.daemon = True
            timer.start()
            try:
                yield SimpleNamespace(ui=terminal, pipe=pipe, send=send,
                                      releases=releases, output=output)
            finally:
                timer.cancel()
                # Win32 pipe.close() signals EOF and can queue another input callback.
                release_waiters()
                terminal.close()
                for thread in senders:
                    thread.join(timeout=1)
                self.assertFalse(any(thread.is_alive() for thread in senders), "keyboard sender did not stop")
                self.assertFalse(expired.is_set(), "terminal interaction exceeded the watchdog timeout")
                if failures:
                    raise failures[0]

    def observe(self, terminal, callback):
        """Inspect the control that the running application actually rendered."""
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

    def wait(self, event):
        self.assertTrue(event.wait(3), "expected terminal state was not reached")
