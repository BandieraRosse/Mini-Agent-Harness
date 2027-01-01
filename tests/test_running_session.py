"""Live slash commands keep the current action and its input queue intact."""
import asyncio
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import commands, sudo
from miniagent.session_manager import SessionManager
from miniagent.sessions import Session
from tests.storage_case import StorageCase
from tests.terminal_case import LiveTerminalCase


class RunningSessionTests(LiveTerminalCase, StorageCase):
    def test_resume_tab_and_typing_do_not_wait_for_history_io(self):
        with self.terminal() as env:
            reading, release, typed, listed = [threading.Event() for _ in range(4)]
            env.releases.append(release)
            def slow_list(*, brief):
                self.assertTrue(brief)
                reading.set()
                release.wait(4)
                return [dict(id='123', title='example', updated_at='')]
            session = Mock(data={'id': 'current'})
            session.list_saved.side_effect = slow_list
            app = SimpleNamespace(ui=env.ui, session=session, skills=Mock(), agent=Mock(), processes=Mock())
            commands.bind_completer(app, env.ui.completer)
            def inspect(sender, text):
                buf = sender.current_buffer
                if buf.text == '/resume 1':
                    typed.set()
                    if buf.complete_state and buf.complete_state.completions:
                        listed.set()
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('/res\t')
                self.wait(reading)
                env.pipe.send_text('1')
                self.wait(typed)
                release.set()
                self.wait(listed)
                env.pipe.send_text('\x1b[B\r')
            self.observe(env.ui, inspect)
            env.send(keys)
            self.assertEqual(env.ui.read(), '/resume 123')
            session.list_saved.assert_called_once_with(brief=True)

    def test_running_resume_filters_and_previews_without_switching_or_mutating(self):
        root = Path(os.environ['MINIAGENT_HOME'])
        target = Session(root, 'deepseek', 'model')
        self.addCleanup(target.close)
        target.append(dict(role='user', content='another title'))
        target.append(dict(role='assistant', content='needle answer'))
        session = Session(root, 'deepseek', 'model')
        self.addCleanup(session.close)
        session.append(dict(role='user', content='current title'))
        with self.terminal() as env:
            app = SimpleNamespace(ui=env.ui, session=session, load=Mock())
            app.manager = SessionManager(app)
            env.ui.running_command = lambda text: commands.running(app, text)
            opened, preview, closed = [threading.Event() for _ in range(3)]
            def inspect(sender, text):
                if env.ui.has_pending_inputs():
                    closed.set()
                info = sender.menu_window.render_info
                if not info:
                    return
                content = info.ui_content
                rows = [''.join(part[1] for part in content.get_line(i)) for i in range(content.line_count)]
                if any('another title' in row for row in rows):
                    opened.set()
                if any('needle answer' in row for row in rows):
                    preview.set()
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('/resume\r')
                self.wait(opened)
                env.pipe.send_text('needle\r')
                self.wait(preview)
                env.pipe.send_text('\rnext\r')
            def work():
                self.wait(closed)
                self.assertEqual(env.ui.take_pending_inputs(), ['next'])
            self.observe(env.ui, inspect)
            env.send(keys)
            env.ui.run_action(work, allow_input=True)
            app.load.assert_not_called()
            self.assertEqual(session.messages[0]['content'], 'current title')
            self.assertEqual(len(session.messages), 1)
            self.assertEqual(list(env.ui.editor.history.get_strings()), ['next'])
            direct = commands.running(app, '/resume ' + target.data['id'][-8:])()
            self.assertIn('needle answer', direct['panel'].text())
            with self.assertRaises(ValueError):
                commands.running(app, '/resume manage')

    def test_running_sudo_off_invalidates_an_unfinished_handoff(self):
        with self.terminal() as env, patch.object(sudo, '_timestamp', return_value=True) as timestamp:
            ui = env.ui
            grant = ui.sudo = sudo.SudoGrant()
            ui._cancel_event = threading.Event()
            async def handoff(link):
                grant.revoke()
                return True
            with patch.object(sudo, '_handoff', handoff):
                asyncio.run(sudo._running_authorize(ui, grant, False, ui._cancel_event, grant.generation))
            self.assertFalse(grant.label)
            timestamp.assert_called_once_with('-k')

    def test_running_sudo_uses_async_handoff_not_prompt_or_history(self):
        with self.terminal() as env, patch.object(sudo, 'supported', return_value=True), \
                patch.object(sudo, '_handoff', return_value=True) as handoff, \
                patch.object(sudo, '_timestamp', return_value=True):
            ui = env.ui
            grant = ui.sudo = Mock(label='sudo')
            enabled = threading.Event()
            grant.enable.side_effect = lambda once: enabled.set()
            app = SimpleNamespace(ui=ui, processes=SimpleNamespace(sudo=grant))
            ui.running_command = lambda text: commands.running(app, text)
            def work():
                env.pipe.send_text('/sudo once\r')
                self.wait(enabled)
                self.assertFalse(ui.has_pending_inputs())
                self.assertEqual(list(ui.editor.history.get_strings()), [])
            ui.run_action(work, allow_input=True)
            grant.enable.assert_called_once_with(True)
            handoff.assert_awaited_once_with(None)
            ui.approval = 'read-only'
            with self.assertRaises(ValueError):
                commands.running(app, '/sudo')
            with self.assertRaises(ValueError):
                commands.running(app, '/sudo invalid')
