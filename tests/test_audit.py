"""Repository checks use synthetic files; no dependence on the current worktree."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import audit, check_complexity, check_docs


class DocumentationChecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name in check_docs.ENTRY:
            (self.root / name).write_text('# Entry\n', encoding='utf-8-sig')
        self.docs = self.root / 'docs'
        self.docs.mkdir()
        self.index = self.docs / 'README.md'
        self.guide = self.docs / 'guide.md'

    def errors(self):
        return check_docs.inspect_docs(self.root)[1]

    def test_chinese_duplicate_slugs_punctuation_and_code(self):
        self.index.write_text('[guide](guide.md#标题-a-b-1)\n[ref]: guide.md#标题-a-b', encoding='utf-8')
        self.guide.write_text('## 标题： `A-B`？\n## 标题： `A-B`？\n'
                              '````md\n## ignore\n```\n[bad](missing)\n````\n'
                              '~~~\n## ignored\n~~~\n`[bad](missing)`\n[local](#标题-a-b)', encoding='utf-8')
        docs, errors = check_docs.inspect_docs(self.root)
        self.assertEqual(errors, [])
        self.assertEqual(docs['docs/guide.md'].anchors, {'标题-a-b', '标题-a-b-1'})
        self.assertEqual(len(docs['docs/guide.md'].sections), 2)

    def test_missing_anchor_reverse_link_and_document(self):
        self.index.write_text('[guide](guide.md#旧标题)\n![image](absent.png)', encoding='utf-8')
        self.guide.write_text('# 新标题\n[link](../README.md#entry)', encoding='utf-8')
        errors = self.errors()
        self.assertEqual(len(errors), 2)
        self.assertIn('missing heading', errors[0])
        self.assertIn('absent.png', errors[1])

    def test_index_requires_an_actual_link_and_valid_utf8(self):
        self.index.write_text('`[guide](guide.md)`', encoding='utf-8')
        self.guide.write_text('# Guide', encoding='utf-8')
        self.assertIn('not linked', self.errors()[0])
        self.guide.write_bytes(b'\xff')
        self.assertIn('UTF-8', self.errors()[0])

    def test_direct_content_counts_fences_and_h4_but_not_child_sections(self):
        doc = check_docs.parse('# Root\n## A\n```\n## example\n```\n#### Sub\n' + '字' * 4100 + '\n### B\nabc')
        self.assertEqual([s[1] for s in doc.sections], ['Root', 'A', 'B'])
        self.assertGreater(doc.sections[1][2], 4000)
        self.assertEqual(doc.sections[2][2], 1)
        self.assertIn('long paragraph', doc.notes[0])


class SourceChecks(unittest.TestCase):
    def test_test_size_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'case.py'
            for size, expected in [(1000, 0), (1001, 1)]:
                path.write_text('# comment\n' * size, encoding='utf-8')
                self.assertEqual(len(list(audit.test_size_errors(path.parent))), expected)

    def test_nested_span_and_decorator(self):
        source = '@register\nasync def outer():\n    def inner():\n        pass\n    return inner'
        self.assertEqual([span[:3] for span in audit.spans(source)], [('outer', 1, 5), ('inner', 3, 4)])

    def test_incremental_hunks_and_untracked_fallback(self):
        diff = b'@@ -1,0 +2,3 @@\n@@ -8 +11 @@\n@@ -16 +17,0 @@'
        with patch('subprocess.check_output', return_value=diff):
            ranges = list(audit.changed_ranges('docs/a.md'))
        self.assertEqual(ranges, [(2, 4), (11, 11), (17, 17)])
        self.assertFalse(audit.touches(ranges, 5, 10))
        self.assertTrue(audit.touches(ranges, 4, 8))
        self.assertTrue(audit.touches([], 4, 8))
        self.assertEqual(audit.topic('miniagent/tools/files.py'), 'tools')

    def test_disappeared_and_improved_baseline_entries(self):
        old = {'a': {'CCN': 27}, 'b': {'args': 8}, 'c': {'CCN': 18}}
        current = {'a': {'CCN': 21}, 'c': {'CCN': 18}}
        self.assertEqual(list(check_complexity.slack(old, current)),
                         ['a CCN: review limit 27 -> 21', 'b args: review limit 8 -> 7'])
