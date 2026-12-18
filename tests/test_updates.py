import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent import updates


class StartupUpdateTests(unittest.TestCase):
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
            with patch.object(updates, '__file__', str(release / 'miniagent' / 'updates.py')), \
                    patch.object(updates, 'user_directory', return_value=root / 'config'), \
                    patch.dict(sys.modules, {'miniagent._installer': installer}):
                ui.choose.return_value = 'later'
                self.assertFalse(updates.check_for_update(ui))
                installer.download.assert_called_once_with(updates.UPDATE_SOURCE + '/manifest.json', 16_384,
                                                           timeout=2, direct=True, quiet=True)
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
