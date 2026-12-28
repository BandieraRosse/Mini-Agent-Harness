"""Local Git previews neither observe tools nor append model messages."""
import os
from pathlib import Path
import subprocess
from unittest.mock import patch

from miniagent import workspace_diff
from tests.storage_case import StorageCase


class WorkspaceDiffTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.root = Path(os.environ['MINIAGENT_HOME']).resolve() / 'project'
        self.root.mkdir()
        self.app = self.terminal_app(self.root)

    def git(self, *args):
        subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True,
                       env={k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')})

    def test_stages_literal_paths_and_bounded_redacted_preview(self):
        self.git('init', '-q')
        name = '中文 [1].txt'
        tracked = self.root / name
        tracked.write_text('original\n', encoding='utf-8')
        self.git('--literal-pathspecs', 'add', '--', name)
        tracked.write_text('changed\n', encoding='utf-8')
        (self.root / 'more.txt').write_text('hidden-token\n' + 'z' * 33000, encoding='utf-8')
        (self.root / 'binary.dat').write_bytes(b'a\x00b')
        self.app.ui.redact.add('hidden-token')
        rows = dict(workspace_diff._options(self.app))
        self.assertEqual(len(rows), 4)
        self.assertIn('+1 -1', rows['未暂存', name])
        self.assertIn('+1 -0', rows['已暂存', name])
        def text(stage, path):
            return workspace_diff._preview(self.app, (stage, path)).text()
        self.assertIn('+changed', text('未暂存', name))
        self.assertIn('+original', text('已暂存', name))
        self.assertNotIn('changed', text('已暂存', name))
        self.assertIn('二进制', text('未跟踪', 'binary.dat'))
        self.assertNotIn('hidden-token', text('未跟踪', 'more.txt'))
        self.assertIn('截断', text('未跟踪', 'more.txt'))
        with patch.object(self.app.ui, 'choose', return_value=('未暂存', name)), \
                patch.object(self.app.ui, 'print') as output:
            workspace_diff.show(self.app, '')
            self.assertIn('+changed', output.call_args.args[0])
        self.assertEqual(self.app.session.messages, [])

    def test_restricts_paths_and_reports_non_repository(self):
        for path in ('../outside', '.env', '.git/config', 'dir/test.key'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                workspace_diff._preview(self.app, ('未跟踪', path))
        with self.assertRaisesRegex(ValueError, 'Git'):
            workspace_diff.show(self.app, '')
        with self.assertRaisesRegex(ValueError, '用法'):
            workspace_diff.show(self.app, '--anything')
