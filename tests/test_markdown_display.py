import unittest

from miniagent.markdown_display import markdown_fragments
from miniagent.transcript import TextRecord


class MarkdownDisplayTests(unittest.TestCase):
    def test_headings_lists_inline_styles_and_links(self):
        shown = list(markdown_fragments('# 标题\n- **重点** 和 `代码`\n1. [文档](https://example.org)\n'))
        self.assertEqual(''.join(text for _, text in shown), '标题\n• 重点 和 代码\n1. 文档 (https://example.org)\n')
        self.assertIn(('class:md.h1', '标题'), shown)
        self.assertIn(('class:md.list', '• '), shown)
        self.assertIn(('class:md.list', '1. '), shown)
        self.assertIn(('class:md.lead', '重点'), shown)
        self.assertIn(('class:md.code', '代码'), shown)
        self.assertIn(('class:md.link', '文档'), shown)

    def test_emphasis_depends_on_context_not_order_or_width(self):
        source = '## **标题** ##\n###### 小标题\n**正文** *提示*\n  2) **开头** 和 **正文**'
        for width in (12, 100):
            shown = list(markdown_fragments(source, width))
            self.assertIn(('class:md.h2', '标题'), shown)
            self.assertIn(('class:md.h3', '小标题'), shown)
            self.assertIn(('class:md.emphasis', '提示'), shown)
            self.assertIn(('class:md.lead', '开头'), shown)
            self.assertEqual(shown.count(('class:md.strong', '正文')), 2)

    def test_table_wraps_chinese_and_keeps_code_and_escaped_pipe(self):
        from prompt_toolkit.utils import get_cwidth
        source = ('| 项目 | 情况 |\n|:---|---:|\n'
                  '| **机型** | `Acer` SFA16‑71（x64）\\| BIOS 1.00 / 2025‑04 |\n')
        for width in (20, 80):
            parts = list(markdown_fragments(source, width))
            self.assertIn(('class:md.code', 'Acer'), parts)
            self.assertIn(('class:md.header', '项目'), parts)
            self.assertIn(('class:md.strong', '机型'), parts)
            text = ''.join(t for _, t in parts)
            self.assertEqual(text.count('|'), 1)
            self.assertTrue(all(get_cwidth(row) <= width for row in text.splitlines()))
        fenced = list(markdown_fragments('```\n' + source + '```\n'))
        self.assertEqual(''.join(t for _, t in fenced), source)
        narrow = ''.join(t for _, t in markdown_fragments(source, 10))
        self.assertIn('项目  机型', narrow)

    def test_quotes_rules_and_checkboxes_preserve_numbering_and_inline_styles(self):
        source = ('> **说明** 和 `code`\n---\n- [x] **完成**\n  * [ ] 待办\n2. [X] 复核\n'
                  '- [x](https://example.org)\n[x] 原文\n>1\n***\n___')
        original = list(markdown_fragments(source))
        self.assertEqual(''.join(t for _, t in original),
                         '> 说明 和 code\n---\n• [x] 完成\n  • [ ] 待办\n2. [X] 复核\n'
                         '• x (https://example.org)\n[x] 原文\n>1\n***\n___')
        shown = list(markdown_fragments(source, markdown_mode='detailed'))
        self.assertEqual(''.join(t for _, t in shown),
                         '│ 说明 和 code\n───\n☑ 完成\n  ☐ 待办\n2. ☑ 复核\n'
                         '• x (https://example.org)\n[x] 原文\n>1\n───\n───')
        self.assertIn(('class:md.strong', '说明'), shown)
        self.assertIn(('class:md.lead', '完成'), shown)

    def test_markdown_rule_survives_transcript_selection(self):
        from miniagent.terminal_layout import _copy_transcript_range, _transcript_layout
        parts = list(markdown_fragments('A\n---\nB', markdown_mode='detailed'))
        snapshot, tabs, decorations, _, _ = _transcript_layout(parts)
        text = ''.join(t for _, t in snapshot)
        self.assertEqual(_copy_transcript_range(text, tabs, 0, len(text), decorations), 'A\n───\nB')

    def test_diff_color_is_scoped_to_explicit_fences(self):
        for fence in ('```diff', '~~~patch'):
            body = '--- a/file\n+++ b/file\n@@ -1 +1 @@\n- [x] **old**\n+ new\n'
            shown = list(markdown_fragments(fence + '\n' + body + fence[:3] + '\n```text\n+ plain\n```'))
            self.assertEqual(''.join(t for _, t in shown), body + '+ plain\n')
            self.assertEqual([style for style, _ in shown], ['class:diff.header'] * 3 + [
                'class:diff.remove', 'class:diff.add', 'class:md.code'])

    def test_table_breaks_measure_longest_line_and_leave_code_literal(self):
        source = '| A | B |\n|---|---|\n| 中文<br>新<BR />行 | `<br>` |\n正文<br>原样'
        shown = list(markdown_fragments(source))
        self.assertIn(('class:md.code', '<br>'), shown)
        self.assertEqual(''.join(t for _, t in shown).splitlines(),
                         ['A     B', '──────────', '中文  <br>', '新    ', '行    ', '正文<br>原样'])
        narrow = ''.join(t for _, t in markdown_fragments(source, 10))
        self.assertIn('A  中文\n新\n行\nB  <br>', narrow)

    def test_inline_math_and_symbols_protect_literal_contexts(self):
        source = (r'成本 $5 到 $10，$HOME；\(\alpha\cdot n + \beta \geq 1\)，'
                  r'`\(\pi\)` 和 [\(x\)](https://example.org)')
        shown = list(markdown_fragments(source))
        self.assertIn(('class:md.math', 'α · n + β ≥ 1'), shown)
        self.assertEqual(''.join(t for _, t in shown),
                         r'成本 $5 到 $10，$HOME；α · n + β ≥ 1，\(\pi\) 和 \(x\) (https://example.org)')
        display = r'\[\Delta=\left(\theta\,n\right)\times\sqrt{\pi}\]'
        self.assertEqual(list(markdown_fragments(display)), [('class:md.math', 'Δ = (θ n) × √(π)')])

    def test_streamed_math_and_unsupported_inline_input(self):
        for body in [r'\unknown{x}', r'\frac{a}', r'\left(x\right]', 'x' * 4100]:
            source = r'\(' + body + r'\)'
            self.assertEqual(''.join(t for _, t in markdown_fragments(source)), source)
        record = TextRecord(r'前缀 \(\pi', markdown=True)
        self.assertEqual(list(record.render(enhanced=True, live=True)), [('', record.text)])
        record.update_reply(record.text + '\\)\n')
        self.assertIn(('class:md.math', 'π'), list(record.render(enhanced=True, live=True)))
        self.assertEqual(list(record.render(enhanced=False)), [('class:', '前缀 \\(\\pi\\)\n')])

    def test_display_math_with_chinese_labels_and_split_fraction(self):
        total = r'''T_{\text{Dune}}(N)=
T_{\text{进入}}
+T_{\text{特权操作}}(N)
+T_{\text{同步}}
+T_{\text{退出}}'''
        speedup = r'''\text{Speedup}(N)=
\frac{T_{\text{Linux}}(N)}
{T_{\text{Dune}}(N)}'''
        for start, end in [(r'\[', r'\]'), ('[', ']'), ('$$', '$$')]:
            source = f'{start}\n{total}\n{end}\n\n比较：\n{start}\n{speedup}\n{end}   '
            parts = list(markdown_fragments(source))
            self.assertEqual(''.join(t for _, t in parts),
                             'T_Dune(N) = T_进入 + T_特权操作(N) + T_同步 + T_退出\n\n比较：\n'
                             'Speedup(N) = T_Linux(N) / T_Dune(N)')
            self.assertEqual(sum(style == 'class:md.math' for style, _ in parts), 2)

    def test_math_groups_and_literal_labels(self):
        for source, expected in [
            (r'\[\frac{a+b}{\frac{c}{d}}\]', '(a + b) / (c / d)'),
            (r'$$x/\frac{1}{2}$$', 'x/(1 / 2)'),
            (r'\[T_{\text{C++}} = \sqrt{x^{2}+y_i}\]', 'T_(C++) = √(x^2 + y_i)'),
        ]:
            self.assertEqual(list(markdown_fragments(source)), [('class:md.math', expected)])

    def test_math_does_not_capture_code_ordinary_brackets_or_currency(self):
        formula = r'\[\frac{a}{b}\]'
        for source in (f'```tex\n{formula}\n```', f'`{formula}`', '    ' + formula):
            self.assertEqual(list(markdown_fragments(source))[0][0], 'class:md.code')
            self.assertEqual(''.join(t for _, t in markdown_fragments(source)).strip(), formula)
        source = '[\n1, 2\n]\n[\n**正文**\n]\n\\[literal\\]\n$5 + $10\n'
        self.assertEqual(''.join(t for _, t in markdown_fragments(source)),
                         '[\n1, 2\n]\n[\n正文\n]\n[literal]\n$5 + $10\n')

    def test_unknown_or_invalid_math_falls_back_to_source(self):
        for body in (r'\frac{a}', r'\frac{a}{b}}', r'\frac{}{b}', r'\unknown{a} *b*',
                     r'\sqrt{' * 50 + 'x' + '}' * 50):
            source = '\\[\n' + body + '\n\\]\n'
            self.assertEqual(''.join(t for _, t in markdown_fragments(source)), source)

    def test_math_waits_for_closing_line_and_does_not_mutate_source(self):
        source = '\\[\n' + r'\frac{a}{b}' + '\n\\]'
        record = TextRecord(source, markdown=True)
        self.assertEqual(''.join(t for _, t in record.render(enhanced=True, live=True)), source)
        record.update_reply(source + '\n')
        self.assertEqual(list(record.render(enhanced=True, live=True)), [('class:md.math', 'a / b\n')])
        self.assertEqual(''.join(t for _, t in record.render(enhanced=False)), source + '\n')
        self.assertEqual(record.text, source + '\n')

    def test_fences_escapes_and_unclosed_markers(self):
        source = '```python\n\t**literal**\n```\n\\**escaped** and **open\n``a ` b``\n'
        shown = list(markdown_fragments(source))
        self.assertEqual(''.join(text for _, text in shown), '\t**literal**\n**escaped** and **open\na ` b\n')
        self.assertIn(('class:md.code', '\t**literal**\n'), shown)
        self.assertIn(('class:md.code', 'a ` b'), shown)
        self.assertFalse(any(style in ('class:md.strong', 'class:md.emphasis') for style, _ in shown))
