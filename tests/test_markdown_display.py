import unittest

from miniagent.markdown_display import markdown_fragments


class MarkdownDisplayTests(unittest.TestCase):
    def test_headings_lists_inline_styles_and_links(self):
        shown = list(markdown_fragments('# 标题\n- **重点** 和 `代码`\n1. [文档](https://example.org)\n'))
        self.assertEqual(''.join(text for _, text in shown), '标题\n• 重点 和 代码\n1. 文档 (https://example.org)\n')
        self.assertIn(('class:heading', '标题'), shown)
        self.assertIn(('class:heading', '重点'), shown)
        self.assertIn(('class:md.code', '代码'), shown)
        self.assertIn(('class:md.link', '文档'), shown)

    def test_table_wraps_chinese_and_keeps_code_and_escaped_pipe(self):
        from prompt_toolkit.utils import get_cwidth
        source = ('| 项目 | 情况 |\n|:---|---:|\n'
                  '| **机型** | `Acer` SFA16‑71（x64）\\| BIOS 1.00 / 2025‑04 |\n')
        for width in (20, 80):
            parts = list(markdown_fragments(source, width))
            self.assertIn(('class:md.code', 'Acer'), parts)
            self.assertIn(('class:heading', '机型'), parts)
            text = ''.join(t for _, t in parts)
            self.assertEqual(text.count('|'), 1)
            self.assertTrue(all(get_cwidth(row) <= width for row in text.splitlines()))
        fenced = list(markdown_fragments('```\n' + source + '```\n'))
        self.assertEqual(''.join(t for _, t in fenced), source)
        narrow = ''.join(t for _, t in markdown_fragments(source, 10))
        self.assertIn('项目  机型', narrow)

    def test_fences_escapes_and_unclosed_markers(self):
        source = '```python\n\t**literal**\n```\n\\**escaped** and **open\n``a ` b``\n'
        shown = list(markdown_fragments(source))
        self.assertEqual(''.join(text for _, text in shown), '\t**literal**\n**escaped** and **open\na ` b\n')
        self.assertIn(('class:md.code', '\t**literal**\n'), shown)
        self.assertIn(('class:md.code', 'a ` b'), shown)
        self.assertFalse(any(style == 'class:heading' for style, _ in shown))
