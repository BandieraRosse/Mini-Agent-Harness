"""On-disk compatibility, failure isolation, and history consumers across segments."""
import gzip
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import session_checkpoint as snapshots
from miniagent.session_catalog import storage_label
from miniagent.session_journal import read_checkpoint, signature
from miniagent.session_manager import SessionManager
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from tests.compaction_case import CompactionCase
from tests.storage_case import StorageCase
from tests.test_sessions import tool_message


class SnapshotTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.workspace = Path(os.environ['MINIAGENT_HOME'])
        self.owner = self.session()
        self.path = self.owner.path
        self.history = snapshots.history_dir(self.path)
        target = patch.object(snapshots, 'SEGMENT_TARGET', 160)
        target.start()
        self.addCleanup(target.stop)

    def session(self, *, save=True):
        session = Session(self.workspace, 'openai', 'model', save=save)
        self.addCleanup(session.close)
        return session

    def populate(self):
        self.owner.append(dict(role='user', content='问题 🌳' * 20))
        self.owner.append(dict(role='assistant', content='old body ' * 22))
        self.owner.append(dict(role='user', content='next'))
        self.owner.save()

    def test_legacy_upgrade_no_save_fast_listing_search_and_journal(self):
        self.populate()
        legacy = json.dumps(self.owner.data).encode()
        self.path.write_bytes(legacy)
        self.assertEqual(self.session(save=False).load('latest').messages, self.owner.messages)
        self.assertEqual(self.path.read_bytes(), legacy)
        self.owner.save()
        self.assertEqual(json.loads(self.path.read_bytes())['version'], 2)
        self.owner.append(dict(role='assistant', content='journal'), counts={'prompt': 3, 'completion': 4,
                                                                           'cached': 1, 'reasoning': 0})
        with patch('miniagent.session_catalog.read_checkpoint', side_effect=AssertionError('slow path')):
            row, = self.owner.list_saved(brief=True)
            self.assertEqual(row['id'], self.path.stem)
        found, = self.owner.list_saved(searchable=True)
        self.assertIn('old body', found['search'])
        self.assertEqual(found['count'], 4)
        live = self.session().load(self.path.stem, view=True)
        self.assertEqual(live.messages, self.owner.messages)
        self.assertEqual(live.data['message_usage']['3']['prompt'], 3)
        self.owner.append(dict(role='user', content='second journal'))
        self.assertEqual(live._read_session(self.path.stem, live=True, incremental=True)['messages'],
                         self.owner.messages)
        self.owner.close()
        self.assertEqual(self.session().load('latest').messages, live.messages + [{'role': 'user', 'content': 'second journal'}])
        self.assertFalse(self.path.with_suffix('.jsonl').exists())

    def test_freezes_only_complete_batches_and_reuses_unchanged_files(self):
        self.populate()
        stamps = {p: signature(p)[0] for p in self.history.glob('*.json.gz')}
        self.assertEqual(len(stamps), 2)
        self.owner.append(dict(role='assistant', content='tail'))
        with patch.object(snapshots, '_unpack', side_effect=AssertionError('reopened unchanged segment')):
            self.owner.save()
        self.assertEqual(stamps, {p: signature(p)[0] for p in self.history.glob('*.json.gz')})
        self.assertEqual(read_checkpoint(self.path)['messages'], self.owner.messages)

    def test_rechecks_mutations_and_redacts_all_fields(self):
        self.populate()
        self.owner.redact.add('private-value')
        fake = 'sk-' + 'z' * 24
        self.owner.messages[0]['content'] = 'private-value ' + fake
        self.owner.data['draft'] = 'private-value'
        self.owner.save()
        restored = read_checkpoint(self.path)
        self.assertEqual(restored['messages'][0]['content'], '[REDACTED] [REDACTED]')
        self.assertEqual(restored['draft'], '[REDACTED]')
        for path in [self.path, *self.history.glob('*')]:
            payload = path.read_bytes()
            if path.suffix == '.gz':
                payload = gzip.decompress(payload)
            self.assertNotIn(b'private-value', payload)
            self.assertNotIn(fake.encode(), payload)

    def test_failed_root_replace_preserves_previous_snapshot_and_recoverable_journal(self):
        self.populate()
        self.owner.append(dict(role='assistant', content='large' * 100))
        before = {p: p.read_bytes() for p in self.owner.directory.rglob('*') if p.is_file()}
        replace = os.replace

        def fail_root(source, destination):
            if destination == self.path:
                raise OSError('failed root')
            replace(source, destination)

        with patch('miniagent.session_checkpoint.os.replace', fail_root), self.assertRaisesRegex(OSError, 'failed root'):
            self.owner.save()
        self.assertEqual(before, {p: p.read_bytes() for p in self.owner.directory.rglob('*') if p.is_file()})
        self.assertEqual(read_checkpoint(self.path)['messages'], self.owner.messages)
        self.assertTrue(self.owner.dirty)

    def test_limits_checked_before_commit_and_before_journal_append(self):
        self.populate()
        with patch('miniagent.session_journal.JOURNAL_LIMIT', 100):
            self.owner.append(dict(role='assistant', content='中文' * 60))
        self.assertFalse(self.path.with_suffix('.jsonl').exists())
        self.assertEqual(read_checkpoint(self.path)['messages'], self.owner.messages)
        self.owner.append(dict(role='user', content='journal'))
        stamp = signature(self.path)
        for key in ('FILE_LIMIT', 'SESSION_LIMIT'):
            with self.subTest(key=key), patch.object(snapshots, key, 650):
                self.owner.data['draft'] = '🌳' * 300
                with self.assertRaises(snapshots.CapacityError):
                    self.owner.save()
                self.assertEqual(signature(self.path), stamp)
        self.assertEqual(read_checkpoint(self.path)['messages'], self.owner.messages)

    def test_oversized_legacy_is_visible_not_empty_and_cannot_be_overwritten(self):
        self.populate()
        with patch.object(snapshots, 'FILE_LIMIT', 20):
            for options in ({'brief': True}, {'all_sessions': True}):
                row, = self.owner.list_saved(**options)
                self.assertEqual(row['status'], 'oversized')
                self.assertTrue(row['count'])
            with self.assertRaises(snapshots.CapacityError):
                self.session(save=False).load('latest')

    def test_invalid_segment_cannot_be_accepted_or_silently_replaced(self):
        self.populate()
        original = self.path.read_bytes()
        part = next(self.history.glob('*.json.gz'))
        part.write_bytes(b'[]')
        with self.assertRaises(ValueError):
            read_checkpoint(self.path)
        with self.assertRaises(ValueError):
            self.owner.save()
        self.assertEqual(self.path.read_bytes(), original)
        part.unlink()
        with self.assertRaises(FileNotFoundError):
            self.session(save=False).load(self.path.stem)
        manifest = json.loads(original)
        manifest['history'][0][0] = '../outside'
        self.path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'digest'):
            read_checkpoint(self.path)

    def test_declared_sizes_checksums_and_message_count_are_enforced(self):
        self.populate()
        original = self.path.read_bytes()
        for size in (True, -1, snapshots.FILE_LIMIT + 1, 1):
            manifest = json.loads(original)
            manifest['history'][0][1] = size
            self.path.write_bytes(json.dumps(manifest).encode())
            with self.subTest(size=size), self.assertRaises(ValueError):
                read_checkpoint(self.path)
        manifest = json.loads(original)
        manifest['message_count'] += 1
        self.path.write_bytes(json.dumps(manifest).encode())
        with self.assertRaisesRegex(ValueError, 'count'):
            read_checkpoint(self.path)
        self.path.write_bytes(original)
        part = next(self.history.glob('*.json.gz'))
        blob = gzip.decompress(part.read_bytes())
        part.write_bytes(gzip.compress(b' ' * len(blob)))
        with self.assertRaisesRegex(ValueError, '校验'):
            read_checkpoint(self.path)

    def test_cross_segment_tool_pair_and_interruption_are_not_replayed(self):
        self.owner.append(dict(role='user', content='go'))
        self.owner.append(tool_message('a', 'b'))
        self.owner.append(dict(role='tool', tool_call_id='a', content='{}'))
        self.owner.repair()
        restored = self.session(save=False).load('latest')
        self.assertEqual([m['tool_call_id'] for m in restored.messages[2:]], ['a', 'b'])
        self.assertTrue(json.loads(restored.messages[3]['content'])['interrupted'])
        self.assertEqual(restored.messages, self.owner.messages)

    def test_storage_totals_and_explicit_delete_include_history_and_attachments(self):
        self.populate()
        self.owner.append(dict(role='assistant', content='more' * 4000))
        media = self.path.with_suffix('.media')
        media.mkdir()
        (media / 'sample').write_bytes(b'x' * 1048576)
        self.owner.close()
        other = self.session()
        ui = Mock()
        ui.choose.return_value = 'storage'
        manager = SessionManager(SimpleNamespace(session=other, ui=ui))
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('must not read attachments')):
            label = storage_label(self.path)
        self.assertIn('附件 1 个 1.00 MiB', label)
        self.assertIn(f'合计 {manager.storage_size() / 1048576:.2f} MiB', label)
        manager.actions(other.list_saved()[0])
        ui.notice.assert_called_once_with(label)
        manager.delete(self.path.stem)
        self.assertFalse(any(self.owner.directory.iterdir()))


class SegmentedCompressionTests(CompactionCase):
    @patch.object(snapshots, 'SEGMENT_TARGET', 512)
    def test_many_compactions_preserve_original_ids_and_tool_results(self):
        self.raw.append(dict(role='user', content='keep this instruction'))
        self.command('old result')
        for i in range(10):
            self.raw.append(dict(role='assistant', content=str(i) + 'abcd' * 400))
            self.reply(summary=f'memory {i}')
            self.assertTrue(self.agent.compact(True))
            self.assertEqual(read_checkpoint(self.session.path)['messages'], self.raw)
        loaded = Session(self.session.workspace, 'deepseek', 'test', save=False).load('latest')
        self.addCleanup(loaded.close)
        self.assertEqual(len(loaded.data['compact_reports']), 10)
        self.assertEqual(loaded.active_messages(), self.session.active_messages())
        tools = ToolRegistry(loaded.workspace, Mock(), Mock(), loaded.redact)
        tools.bind_session(loaded)
        tools._check_cancelled = Mock()
        self.assertEqual(json.loads(tools.execute('read_history', {'id': 3})['content']), self.raw[2])
