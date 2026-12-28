"""Terminal labels are UI state, not session names or transcript output."""
from contextlib import ExitStack
import io
import os
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from prompt_toolkit.data_structures import Size
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.utils import get_cwidth

from miniagent.lifecycle import TerminalPolicy
from miniagent.security import Redactor
from miniagent.terminal_link import TerminalLink
from miniagent.terminal_signals import TerminalSignals
from miniagent.tools.messaging import SessionChannel
from miniagent.ui import STYLES, Terminal
from tests.terminal_case import LiveTerminalCase


FRAMES = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
DISPLAY_ENV = dict(MINIAGENT_ANIMATION='1', MINIAGENT_TERMINAL_TITLE='1', TERM='xterm', STY='')


class SignalTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, DISPLAY_ENV))
        stack.enter_context(patch('miniagent.terminal_signals.ssh_terminal', return_value=False))
        self.clock = stack.enter_context(patch('miniagent.terminal_signals.monotonic', return_value=0))
        self.ui = Terminal(Redactor('private-value'), plain=True)
        self.ui.editor = object()
        self.ui.policy = SimpleNamespace(label='')
        self.output = Mock()
        self.output.encoding.return_value = 'utf-8'
        self.signals = TerminalSignals(self.ui, self.output)
        self.rename('登录')

    def rename(self, name):
        self.ui.set_header('work', 'provider', 'model', save=True, session_title=name)

    def tick(self, now=0):
        self.clock.return_value = now
        return self.signals.tick(self.ui)

    def title(self):
        return self.output.set_title.call_args.args[0]

    def test_session_title_unread_and_peer_activity_are_independent(self):
        self.rename(None)
        self.tick()
        self.assertEqual(self.title(), 'M MiniAgent')
        self.rename('手动改名')
        self.ui.inbox = SessionChannel(None, self.ui, None)
        self.ui.inbox.activity = SimpleNamespace(active_count=2)
        self.ui.inbox.unread = 1
        status = self.ui.session_status(120)
        self.assertEqual(dict(status)['class:session-title'], '手动改名')
        text = ''.join(part for _, part in status)
        self.assertNotIn('协作', text)
        self.assertIn('✉ 1', text)
        self.tick()
        self.assertEqual(self.title(), 'M 手动改名')
        self.tick(25)
        self.assertEqual(self.output.set_title.call_count, 2)
        self.signals.clear()
        self.signals.clear()
        self.output.clear_title.assert_called_once_with()

    def test_spinner_width_phase_and_shared_clock(self):
        self.ui._busy = True
        self.ui.thinking = True
        for index, frame in enumerate(FRAMES):
            line = self.tick(index / 10)
            self.assertEqual(get_cwidth(frame), 1)
            self.assertEqual(line.fragments(), [('class:spinner', f' {frame} '), ('class:compact', '正在思考')])
            self.assertEqual(self.title(), f'M{frame} 登录')
        self.assertEqual(self.tick(1), self.tick(0))
        self.ui.current_tool = SimpleNamespace(name='poll_command')
        self.assertEqual(self.tick(0).marker, self.tick(.2).marker)
        for index, frame in enumerate(FRAMES):
            self.assertEqual(self.tick(index * 3 / 10).marker, frame)
            self.assertEqual(self.title(), f'M{frame} 登录')
        self.assertEqual(self.ui.events, [])

    def test_spinner_colors_distinguish_model_tool_wait_and_reconnect(self):
        self.ui._busy = True
        styles = [self.tick().style]
        self.ui.current_tool = SimpleNamespace(name='run_command')
        styles.append(self.tick().style)
        self.ui.current_tool = SimpleNamespace(name='poll_command')
        styles.append(self.tick().style)
        self.ui.current_tool = None
        self.ui.activity.reset('正在等待后台任务')
        self.assertEqual(self.tick().style, styles[-1])
        self.ui.activity.reconnect(1, 3)
        styles.append(self.tick().style)
        self.assertEqual(styles, ['class:spinner', 'class:spinner.tool', 'class:spinner.wait', 'class:reconnect'])
        self.assertEqual(len({STYLES[s.removeprefix('class:')].split()[0] for s in styles}), 4)

    def test_approval_confirmation_reconnect_and_stopping_override_spinner(self):
        self.ui._busy = True
        self.ui.activity.reconnect(2, 3)
        self.assertEqual(self.tick().style, 'class:reconnect')
        self.assertEqual(self.title(), 'M~ 登录')
        self.ui._approval = {'event': threading.Event()}
        self.assertFalse(self.tick().text)
        self.assertEqual(self.title(), 'M! 登录')
        self.ui._approval = None
        self.ui._pending_queue.waiting = True
        self.assertEqual(self.tick().marker, '?')
        self.assertEqual(self.title(), 'M? 登录')
        self.ui._stopping = True
        self.assertFalse(self.tick().text)
        self.assertEqual(self.title(), 'M 登录')
        self.ui._busy = self.ui._stopping = False
        self.ui._request = {'kind': 'ask', 'label': 'private-value'}
        self.tick()
        self.assertEqual(self.title(), 'M? 登录')

    @patch('miniagent.terminal_app.ensure_app')
    @patch('miniagent.ui.monotonic', return_value=10)
    def test_only_completed_tasks_get_a_brief_checkmark(self, clock, ensure):
        self.ui.run_action(lambda: True, allow_input=True)
        self.tick(11)
        self.assertEqual(self.title(), 'M✓ 登录')
        self.tick(12)
        self.assertEqual(self.title(), 'M 登录')
        self.ui.run_action(lambda: False, allow_input=True)
        self.tick(11)
        self.assertEqual(self.title(), 'M 登录')
        with self.assertRaises(ValueError):
            self.ui.run_action(Mock(side_effect=ValueError), allow_input=True)
        self.tick(40)
        self.assertEqual(self.title(), 'M× 登录')
        self.ui.restore([])
        self.rename('另一个会话')
        self.tick(41)
        self.assertEqual(self.title(), 'M 另一个会话')
        with self.assertRaises(KeyboardInterrupt):
            self.ui.run_action(Mock(side_effect=KeyboardInterrupt), allow_input=True)
        self.tick(11)
        self.assertEqual(self.title(), 'M 另一个会话')

    def test_real_vt_output_sanitizes_and_clears_once(self):
        stream = io.StringIO()
        output = Vt100_Output(stream, lambda: Size(24, 80))
        self.signals = TerminalSignals(self.ui, output)
        self.rename('登录\n\x1b]2;fake\x07\u202eprivate-value\x9c\t修复')
        self.tick()
        self.tick()
        self.signals.clear()
        self.assertEqual(stream.getvalue(), '\x1b]2;M 登录 [REDACTED] 修复\x07\x1b]2;\x07')

    def test_screen_titles_are_ascii_even_when_the_activity_is_unicode(self):
        with patch.dict(os.environ, STY='screen'):
            self.signals = TerminalSignals(self.ui, self.output)
        self.ui._busy = True
        self.rename('测\u0107试')
        for index, frame in enumerate(FRAMES):
            self.assertEqual(self.tick(index / 10).marker, frame)
            self.assertTrue(self.title().isascii())
            self.assertIn(self.title()[1], '|/-\\')

    def test_no_title_on_noninteractive_output_or_opt_out(self):
        self.ui.policy = None
        self.signals = TerminalSignals(self.ui, self.output)
        self.tick()
        self.signals.clear()
        self.ui.policy = SimpleNamespace(label='')
        self.ui._busy = True
        with patch.dict(os.environ, MINIAGENT_TERMINAL_TITLE='0'):
            self.signals = TerminalSignals(self.ui, self.output)
            self.assertNotEqual(self.tick().marker, self.tick(.1).marker)
            self.signals.clear()
        self.output.set_title.assert_not_called()
        self.output.clear_title.assert_not_called()

    def test_static_ascii_ssh_and_unsupported_outputs(self):
        self.ui._busy = True
        with patch.dict(os.environ, MINIAGENT_ANIMATION='0'):
            self.signals = TerminalSignals(self.ui, self.output)
            self.assertEqual(self.tick().marker, self.tick(.2).marker)
            self.output.set_title.assert_called_once_with('M◌ 登录')
        self.output.encoding.return_value = 'ascii'
        self.output.set_title.side_effect = OSError
        with patch('miniagent.terminal_signals.ssh_terminal', return_value=True):
            self.signals = TerminalSignals(self.ui, self.output)
        self.assertEqual(self.tick().marker, '|')
        self.assertEqual(self.tick(.1).marker, '|')
        self.assertEqual(self.tick(.2).marker, '/')
        self.assertEqual(self.output.set_title.call_count, 2)


class LiveSignalsTests(LiveTerminalCase):
    @patch.dict(os.environ, DISPLAY_ENV)
    def test_worker_display_receives_title_and_activity_then_cleanup(self):
        channel = Mock()
        link = TerminalLink(channel, [[24, 90, True], 'DEPTH_8_BIT', False])
        ui = Terminal(Redactor(), attachment=link)
        self.addCleanup(ui.close)
        ui.policy = TerminalPolicy(SimpleNamespace(ui=ui, processes=None), 0, 0, 'save')
        ui.set_header('project', 'p', 'model', save=True, session_title='终端测试')
        drawn = threading.Event()

        def capture(kind, data):
            if kind == 'draw' and ' 终端测试\x07' in data:
                drawn.set()

        channel.send.side_effect = capture
        ui.thinking = True
        self.assertTrue(ui.run_action(lambda: drawn.wait(2), allow_input=True))
        ui.close()
        stream = ''.join(call.args[1] for call in channel.send.call_args_list)
        self.assertRegex(stream, rf'\x1b\]2;M[{FRAMES}] 终端测试\x07')
        self.assertRegex(stream, rf' [{FRAMES}] ')
        self.assertNotRegex(stream, r'[▁-█]')
        self.assertIn('正在思考', stream)
        self.assertEqual(stream.count('\x1b]2;\x07'), 1)

    def test_busy_idle_and_clear_in_running_application(self):
        with self.terminal() as env, patch.dict(os.environ, DISPLAY_ENV):
            ui = env.ui
            ui.policy = TerminalPolicy(SimpleNamespace(processes=None), 0, 0, 'save')
            ui.set_header('work', 'p', 'model', save=True, session_title='动态')
            output = ui.editor.app.output
            frames = set()
            animated = threading.Event()
            completed = threading.Event()

            def observe(title):
                if title == 'M✓ 动态':
                    completed.set()
                elif title.endswith(' 动态') and title[1] in FRAMES:
                    frames.add(title)
                    if len(frames) >= 2:
                        animated.set()

            with patch.object(output, 'set_title', side_effect=observe), patch.object(output, 'clear_title') as clear:
                self.assertTrue(ui.run_action(lambda: animated.wait(2), allow_input=True))
                self.assertTrue(completed.wait(2))
                ui.close()
                clear.assert_called_once_with()
