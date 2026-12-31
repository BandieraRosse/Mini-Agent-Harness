import contextlib
import importlib.util
import io
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent import updates
from miniagent.security import Redactor
from miniagent.tables import get_cwidth
from miniagent.ui import Terminal


class StartupUpdateTests(unittest.TestCase):
    def test_update_notice_waits_for_idle_prompt_and_never_takes_focus(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import DummyInput
        from prompt_toolkit.output import DummyOutput
        from miniagent.terminal_app import build_app
        from miniagent.update_notice import UpdateNotice

        ui = Terminal(Redactor(), plain=True)
        ui.editor = PromptSession(input=DummyInput(), output=DummyOutput())
        app = build_app(ui, {})
        focus = app.layout.current_control
        record = UpdateNotice('9.0.0', '修复\x1b[31m显示\n问题')
        ui.queue_update(record)
        ui._request = {'kind': 'read', 'label': ''}
        ui._busy = True
        app.refresh_status()
        ui._busy = False
        ui._input_buffer.text = 'draft'
        app.refresh_status()
        self.assertEqual(ui._input_buffer.text, 'draft')
        ui._input_buffer.reset()
        ui._request['kind'] = 'ask'
        app.refresh_status()
        self.assertNotIn(record, ui.events)
        ui._request['kind'] = 'read'
        app.refresh_status()
        app.refresh_status()
        self.assertIs(app.layout.current_control, focus)
        self.assertEqual(ui.events.count(record), 1)
        for width in (24, 50, 100):
            text = ''.join(t for _, t in ui.fragments(width=width)).strip()
            self.assertIn('修复显示 问题', text)
            self.assertIn('/update', text)
            self.assertNotIn('\x1b', text)
            self.assertTrue(text.startswith('╭'))
            self.assertEqual(len({get_cwidth(line) for line in text.splitlines()}), 1)
            self.assertLessEqual(get_cwidth(text.splitlines()[0]), width)

    def test_manual_check_supersedes_pending_and_late_background_results(self):
        from miniagent.update_notice import UpdateNotice
        ui = Terminal(Redactor(), plain=True)
        notice = UpdateNotice('9.0.0', None)
        ui.queue_update(notice)
        with patch.object(updates, '_release_markers', return_value=None), patch.object(ui, 'notice'):
            updates.check_for_update(ui, announce_current=True)
        ui.queue_update(notice)
        self.assertIsNone(ui._pending_update)

    def test_only_newer_versions_can_be_skipped_or_installed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            release = root / 'releases' / 'installed'
            release.mkdir(parents=True)
            (release / '.release-sha256').write_text('a' * 64, encoding='ascii')
            (release / '.launcher-directory').write_text(str(root / 'bin'), encoding='utf-8')
            installer = Mock()
            manifest = {'version': updates.__version__, 'sha256': 'b' * 64}
            installer.release_manifest.return_value = manifest
            ui = Mock()
            ui.editor = None
            with patch.object(updates, '__file__', str(release / 'miniagent' / 'updates.py')), \
                    patch.object(updates, 'user_directory', return_value=root / 'config'), \
                    patch.dict(sys.modules, {'miniagent._installer': installer}):
                ui.choose.return_value = 'later'
                self.assertFalse(updates.check_for_update(ui))
                installer.download.assert_called_once_with(updates.UPDATE_SOURCE + '/manifest.json', 16_384,
                                                           timeout=10, direct=True, quiet=True)
                installer.install.assert_not_called()
                ui.choose.assert_not_called()
                manifest['version'] = '999.0.0'
                ui.choose.return_value = 'skip'
                self.assertFalse(updates.check_for_update(ui))
                ui.choose.reset_mock()
                self.assertFalse(updates.check_for_update(ui))
                ui.choose.assert_not_called()
                manifest['sha256'] = 'c' * 64
                ui.choose.return_value = 'install'
                self.assertTrue(updates.check_for_update(ui))
                installer.install.assert_called_once_with(updates.UPDATE_SOURCE, root, root / 'bin',
                                                          expected=manifest, direct=True)
                installer.install.side_effect = KeyboardInterrupt
                self.assertFalse(updates.check_for_update(ui))
                ui.notice.assert_called_with('已取消更新，继续使用当前版本。')

    def test_enhanced_terminal_shows_live_download_card_and_summary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            release = root / 'releases' / 'installed'
            release.mkdir(parents=True)
            (release / '.release-sha256').write_text('a' * 64, encoding='ascii')
            (release / '.launcher-directory').write_text(str(root / 'bin'), encoding='utf-8')
            manifest = {
                'version': '999.0.0',
                'filename': 'miniagent-999.0.0.tar.gz',
                'sha256': 'c' * 64,
                'size': 2048,
            }
            seen_cards = []

            def fake_install(url, prefix, bin_dir, *, expected=None, direct=False,
                             on_progress=None, cancel_event=None):
                self.assertEqual(url, updates.UPDATE_SOURCE)
                self.assertEqual(prefix, root)
                self.assertEqual(bin_dir, root / 'bin')
                self.assertEqual(expected, manifest)
                self.assertTrue(direct)
                self.assertIsNotNone(on_progress)
                self.assertIsNotNone(ui.live_card)
                on_progress({'stage': 'downloading', 'downloaded': 1024, 'total': 2048, 'speed': 512, 'eta': 2})
                seen_cards.append(''.join(text for _, text in ui.live_card.fragments(80, 24)))
                on_progress({'stage': 'done', 'downloaded': 2048, 'total': 2048, 'verified': True})
                return manifest, root / 'bin' / 'miniagent'

            installer = Mock()
            installer.release_manifest.return_value = manifest
            installer.install.side_effect = fake_install
            ui = Mock()
            ui.editor = object()
            ui.color = True
            ui.live_card = None
            ui._cancel_event = threading.Event()
            ui.run_action.side_effect = lambda fn: fn()
            ui.choose.return_value = 'install'
            with patch.object(updates, '__file__', str(release / 'miniagent' / 'updates.py')), \
                    patch.object(updates, 'user_directory', return_value=root / 'config'), \
                    patch.dict(sys.modules, {'miniagent._installer': installer}):
                self.assertTrue(updates.check_for_update(ui))
            self.assertIsNone(ui.live_card)
            self.assertEqual(len(seen_cards), 1)
            self.assertIn('50.0%', seen_cards[0])
            self.assertIn('1.0 KiB / 2.0 KiB', seen_cards[0])
            self.assertIn('512 B/s', seen_cards[0])
            self.assertTrue(ui.notice.call_args.kwargs['on_exit'])
            notice = ui.notice.call_args[0][0]
            self.assertIn('MiniAgent 999.0.0 已安装', notice)
            self.assertIn('2.0 KiB', notice)
            self.assertIn('SHA-256 已校验', notice)

    def test_update_progress_box_aligns_across_widths_stages_and_color_modes(self):
        manifest = {
            'version': '0.6.18',
            'filename': 'miniagent-0.6.18.tar.gz',
            'size': 5_242_880,
            'sha256': 'cf4921673074b73c' * 4,
        }
        events = [
            {'stage': 'manifest'},
            {'stage': 'connecting', 'attempt': 2, 'max_attempts': 3},
            {'stage': 'downloading', 'downloaded': 3_250_000, 'total': 5_242_880, 'speed': 1_850_000, 'eta': 2},
            {'stage': 'downloading', 'downloaded': 3_250_000, 'total': 5_242_880, 'speed': 0, 'eta': None,
             'idle': 5.0, 'stalled': True},
            {'stage': 'retrying', 'error': 'Connection interrupted', 'attempt': 1, 'max_attempts': 2, 'retry_in': 2.0},
            {'stage': 'verifying', 'downloaded': 5_242_880, 'total': 5_242_880},
            {'stage': 'extracting'},
            {'stage': 'precompiling'},
            {'stage': 'installing', 'reused': True},
            {'stage': 'done'},
        ]
        for color in (True, False):
            card = updates.UpdateProgress('0.6.17', '0.6.18', manifest, updates.UPDATE_SOURCE, color=color)
            for event in events:
                card.update(event)
                for cols, rows in ((80, 24), (52, 24), (34, 14), (24, 24)):
                    text = ''.join(part for _, part in card.fragments(cols, rows))
                    lines = [line for line in text.splitlines() if line]
                    widths = [get_cwidth(line) for line in lines]
                    self.assertTrue(all(width <= cols for width in widths), (color, event, cols, widths))
                    if cols >= 30:
                        self.assertEqual(len(set(widths)), 1, (color, event, cols, text))
                        self.assertTrue(lines[0].lstrip().startswith('╭─'))
                        self.assertTrue(lines[-1].lstrip().startswith('╰'))
                text_80 = ''.join(part for _, part in card.fragments(80, 24))
                if event['stage'] == 'downloading' and not event.get('stalled'):
                    self.assertIn('━' if color else '█', text_80)
                    self.assertIn('─' if color else '░', text_80)

    @unittest.skipUnless(importlib.util.find_spec('prompt_toolkit'), 'prompt-toolkit is not installed')
    def test_live_terminal_renders_download_box_and_cancels_on_escape_and_ctrl_c(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        for key in ('\x1b', '\x03'):
            with self.subTest(key=repr(key)), \
                    create_pipe_input() as pipe, \
                    contextlib.redirect_stdout(io.StringIO()):
                def factory(**kwargs):
                    return PromptSession(input=pipe, output=DummyOutput(), **kwargs)

                with patch('sys.stdin.isatty', return_value=True), \
                        patch('prompt_toolkit.PromptSession', side_effect=factory):
                    ui = Terminal(Redactor(), approval='ask')
                ui.editor.app.output.get_size = lambda: Size(rows=24, columns=80)
                ui.set_header('/tmp/work', 'openai', 'gpt', save=False)
                rendered = threading.Event()
                seen_screen = []

                def fake_install(url, prefix, bin_dir, *, expected=None, direct=False,
                                 on_progress=None, cancel_event=None):
                    on_progress({'stage': 'downloading', 'downloaded': 2_621_440,
                                 'total': 5_242_880, 'speed': 1_048_576, 'eta': 3})
                    deadline = updates.time.monotonic() + 4
                    while not cancel_event.is_set() and updates.time.monotonic() < deadline:
                        if ui._app is not None and ui._app.renderer.last_rendered_screen is not None:
                            screen = ui._app.renderer.last_rendered_screen
                            text = '\n'.join(
                                ''.join(screen.data_buffer[y][x].char for x in range(80)).rstrip()
                                for y in range(24)
                            )
                            if '50.0%' in text and '╭─ MiniAgent 更新' in text:
                                seen_screen.append(text)
                                rendered.set()
                                pipe.send_text(key)
                                break
                        cancel_event.wait(0.05)
                    self.assertTrue(cancel_event.wait(4), 'Download was not cancelled by keypress')
                    raise KeyboardInterrupt()

                try:
                    with tempfile.TemporaryDirectory() as folder:
                        root = Path(folder).resolve()
                        release = root / 'releases' / 'installed'
                        release.mkdir(parents=True)
                        (release / '.release-sha256').write_text('a' * 64, encoding='ascii')
                        (release / '.launcher-directory').write_text(str(root / 'bin'), encoding='utf-8')
                        manifest = {
                            'version': '999.0.0',
                            'filename': 'miniagent-999.0.0.tar.gz',
                            'sha256': 'c' * 64,
                            'size': 5_242_880,
                        }
                        installer = Mock()
                        installer.release_manifest.return_value = manifest
                        installer.install.side_effect = fake_install
                        with patch.object(updates, '__file__', str(release / 'miniagent' / 'updates.py')), \
                                patch.object(updates, 'user_directory', return_value=root / 'config'), \
                                patch.object(ui, 'choose', return_value='install'), \
                                patch.dict(sys.modules, {'miniagent._installer': installer}):
                            self.assertFalse(updates.check_for_update(ui))
                finally:
                    ui.close()
                self.assertTrue(rendered.is_set())
                self.assertIsNone(ui.live_card)
                self.assertIn('正在下载更新包', seen_screen[0])
                self.assertIn('Esc / Ctrl+C 取消更新', seen_screen[0])
                self.assertIn('已取消更新，继续使用当前版本。', ''.join(part for _, part in ui.fragments()))
