"""Exercise the default-profile integration without touching a real editor."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from miniagent import commands, vscode_title as title
from miniagent.input import MenuBack
from miniagent.locks import acquire_path_lock


class VSCodeTitleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / 'Code/User/settings.json'
        self.path.parent.mkdir(parents=True)
        self.flag = self.root / 'miniagent/vscode-title'
        for change in (patch.dict(os.environ, clear=True, TERM_PROGRAM='vscode', APPDATA=temp.name,
                                  XDG_CONFIG_HOME=temp.name),
                       patch.object(title.sys, 'platform', 'win32'),
                       patch.object(title.config, 'user_directory', return_value=self.flag.parent)):
            change.start()
            self.addCleanup(change.stop)
        self.ui = Mock(approval='ask', policy=object())
        self.app = Mock(ui=self.ui, policy=self.ui.policy)
        self.app.session.viewer = False
        self.app.args.resume = None

    def menu(self, *actions):
        self.ui.choose.side_effect = ['vscode', *actions]
        commands.terminal_settings(self.app)
        self.app.preferences.save_terminal.assert_not_called()

    def test_startup_preserves_jsonc_and_menu_round_trips(self):
        raw = ('// { "terminal.integrated.tabs.title": "ignored"\r\n{\r\n'
               '\t/* 注释 */ "path": "https://example.org/a,}\\\"/*",\r\n'
               '\t"nested": [{"terminal.integrated.tabs.title": true,},],\r\n}\r\n').encode('utf-8-sig')
        self.path.write_bytes(raw)
        with patch.object(commands, 'search'):
            commands.startup_notices(self.app)
            commands.startup_notices(self.app)
        self.ui.notice.assert_called_once()
        self.assertIn('/settings', self.ui.notice.call_args.args[0])
        expected = raw.replace(b'{\r\n\t', b'{\r\n\t"terminal.integrated.tabs.title": "${sequence}",\r\n\t')
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(self.flag.read_bytes(), b'managed')
        self.menu('restore')
        title.auto_configure(self.ui)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(self.flag.read_bytes(), b'off')
        self.menu('enable')
        self.assertEqual(self.path.read_bytes(), expected)

    def test_never_overwrite_or_claim_an_existing_setting(self):
        for value in ('${process}', '${sequence}', '', 'custom'):
            raw = ('{"terminal.integrated.tabs.title": "' + value + '"}').encode()
            self.path.write_bytes(raw)
            title.auto_configure(self.ui)
            self.menu('restore')
            self.menu('enable')
            self.assertEqual(self.path.read_bytes(), raw)
            self.assertFalse(self.flag.exists())

    def test_later_user_changes_are_respected(self):
        title.auto_configure(self.ui)
        self.assertEqual(title._parse(self.path.read_text(encoding='utf-8'))[0], {title._KEY: '${sequence}'})
        for raw in (b'{"terminal.integrated.tabs.title": "custom"}', b'{}',
                    b'{"other": 1, "terminal.integrated.tabs.title": "${sequence}"}'):
            self.path.write_bytes(raw)
            self.menu('restore')
            title.auto_configure(self.ui)
            self.assertEqual(self.path.read_bytes(), raw)

    def test_invalid_settings_are_untouched(self):
        for raw in (b'', b'\xff', b'[]', b'{,}', b'{"a": [1,,]}', b'{"a":1,"a":2}',
                    b'{"a": NaN}', b'{"a": "oops}', b'{/*', b'{}' + b' ' * 1048576):
            self.path.write_bytes(raw)
            title.auto_configure(self.ui)
            self.assertEqual(self.path.read_bytes(), raw)
        self.ui.notice.assert_not_called()
        self.assertFalse(self.flag.exists())

    def test_unsupported_environments_and_opt_out(self):
        for key in (*title._SKIP, 'SSH_CONNECTION', 'SSH_TTY', 'SSH_CLIENT', 'TERM_PROGRAM',
                    'MINIAGENT_TERMINAL_TITLE', 'MINIAGENT_VSCODE_TITLE'):
            with self.subTest(key=key), patch.dict(os.environ, {key: '0'}):
                title.auto_configure(self.ui)
                self.assertFalse(self.path.exists())
        (self.path.parent / 'profiles').mkdir()
        title.auto_configure(self.ui)
        self.assertFalse(self.path.exists())
        self.ui.notice.assert_not_called()

    def test_non_interactive_viewer_and_read_only(self):
        with patch.object(commands, 'search'):
            self.app.policy = None
            commands.startup_notices(self.app)
            self.app.policy = self.ui.policy
            self.app.session.viewer = True
            commands.startup_notices(self.app)
            self.menu('enable')
            self.app.session.viewer = False
            self.ui.approval = 'read-only'
            commands.startup_notices(self.app)
            self.menu('enable')
        self.assertFalse(self.path.exists())
        self.assertFalse(self.flag.exists())

    def test_menu_back_returns_to_terminal_settings(self):
        self.menu(MenuBack(), None)
        self.assertEqual(self.ui.choose.call_args.args[0], '终端设置')
        self.assertFalse(self.path.exists())

    def test_lock_or_state_write_failure_never_changes_settings(self):
        with acquire_path_lock(self.flag.with_suffix('.lock')):
            title.auto_configure(self.ui)
        with patch.object(title.config, 'write_private', side_effect=PermissionError):
            title.auto_configure(self.ui)
        self.assertFalse(self.path.exists())
        self.assertFalse(self.flag.exists())
        self.ui.notice.assert_not_called()

    def test_concurrent_edit_wins_and_failed_restore_keeps_ownership(self):
        self.path.write_bytes(b'{}')
        replace = title._replace

        def save_first(*args):
            self.path.write_bytes(b'{"other": 2}')
            replace(*args)

        with patch.object(title, '_replace', side_effect=save_first):
            title.auto_configure(self.ui)
        self.assertEqual(self.path.read_bytes(), b'{"other": 2}')
        self.assertFalse(self.flag.exists())
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        title.auto_configure(self.ui)
        with patch.object(title, '_replace', side_effect=PermissionError):
            self.menu('restore')
        self.assertEqual(self.flag.read_bytes(), b'managed')
        self.menu('restore')
        self.assertEqual(self.path.read_bytes(), b'{"other": 2}')
