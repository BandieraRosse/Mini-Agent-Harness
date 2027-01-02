import unittest

from miniagent.markdown_display import BLOCK_FORMATS, markdown_fragments
from miniagent.transcript import TextRecord


class MarkdownDisplayTests(unittest.TestCase):
    def test_block_formats_are_ordered_scoped_and_protected_by_fences(self):
        def notice(lines, index, width):
            if lines[index].startswith('::'):
                return index + 1, [('notice', lines[index][2:][:width])]

        custom = (notice, *BLOCK_FORMATS)
        source = '::hello\n```\n::literal\n```\n$$x^2$$'
        self.assertEqual(list(markdown_fragments(source, 3, block_formats=custom)), [
            ('notice', 'hel'), ('class:md.code', '::literal\n'), ('class:md.math', 'x²')])
        self.assertEqual(list(markdown_fragments('::hello')), [('', '::hello')])
        with self.assertRaises(ValueError):
            list(markdown_fragments('x', block_formats=(lambda lines, i, w: (i, []),)))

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
            (r'\[T_{\text{C++}} = \sqrt{x^{2}+y_i}\]', 'T_(C++) = √(x² + y_i)'),
        ]:
            self.assertEqual(list(markdown_fragments(source)), [('class:md.math', expected)])

    def test_aligned_costs_keep_operators_in_both_modes_and_plain_source(self):
        source = r'''\[
\begin{aligned}
&\text{节省的系统调用代理成本}\\
+&\text{节省的普通虚拟化执行成本}\\
>&\text{新增的 Guest 进入退出成本}\\
+&\text{新增的内存视图同步成本}
\end{aligned}
\]'''
        expected = ('  节省的系统调用代理成本\n+ 节省的普通虚拟化执行成本\n'
                    '> 新增的 Guest 进入退出成本\n+ 新增的内存视图同步成本\n')
        record = TextRecord('', markdown=True)
        for line in source.splitlines(keepends=True):
            record.update_reply(record.text + line)
            self.assertEqual(''.join(t for _, t in record.render(enhanced=True, live=True)), record.text)
        record.update_reply(source + '\n')
        for mode in ('basic', 'detailed'):
            self.assertEqual(list(record.render(enhanced=True, live=True, markdown_mode=mode)),
                             [('class:md.math', expected)])
        self.assertEqual(list(record.render(enhanced=False)), [('class:', source + '\n')])
        self.assertEqual(record.text, source + '\n')

    def test_aligned_measures_chinese_cells_and_drops_only_padding_on_resize(self):
        source = r'$$\boxed{\begin{aligned}\text{速度}&=\frac{a}{b}&&A\\[2mm]x&=2&&B\\\end{aligned}}$$'
        record = TextRecord(source, markdown=True)
        for width, expected in [(80, '速度 = a / b   A\n   x = 2       B'),
                                (10, '速度 = a / b A\nx = 2 B'),
                                (80, '速度 = a / b   A\n   x = 2       B')]:
            self.assertEqual(list(record.render(enhanced=True, width=width)), [('class:md.math', expected)])
        bare = '[\n' + r'\begin{aligned}x&=1\\&=2\end{aligned}' + '\n]'
        self.assertEqual(list(markdown_fragments(bare)), [('class:md.math', 'x = 1\n  = 2')])

    def test_model_break_even_formulas(self):
        # Two frozen replies: no provider, credentials or network in regression tests.
        samples = [
            (r'''设查询次数为 \(n\)：
\[
\begin{aligned}
\text{净收益（纳秒）}&=(80\times75\%-10)n-2000\\
&=50n-2000\\
\text{盈亏平衡：净收益}=0&\iff n=40\\
\text{获益：净收益}>0&\iff n>40\\
\text{最少获益查询次数}&=\boxed{41}
\end{aligned}
\]
单位换算：\(10^{-6}\,\text{秒}=1\,\text{微秒}\)。''',
             ['净收益（纳秒） = (80 × 75%-10)n-2000', '= 50n-2000', '盈亏平衡：净收益 = 0 ⇔ n = 40',
              '获益：净收益 > 0 ⇔ n > 40', '最少获益查询次数 = 41'], '10⁻⁶ 秒 = 1 微秒'),
            (r'''\[
\begin{aligned}
\text{每次净省}&=80\times75\%-10=50\text{纳秒}\\
\text{盈亏平衡}&:50n=2000\Rightarrow n=40\\
\text{获益条件}&:50n>2000\\
\text{最少查询次数}&=\boxed{41\text{次}}
\end{aligned}
\]

时间换算：\(10^{-6}\text{秒}=1\text{微秒}\)。''',
             ['每次净省 = 80 × 75%-10 = 50纳秒', '盈亏平衡 :50n = 2000 ⇒ n = 40',
              '获益条件 :50n > 2000', '最少查询次数 = 41次'], '10⁻⁶秒 = 1微秒'),
        ]
        for source, rows, inline in samples:
            parts = list(markdown_fragments(source))
            math = [text for style, text in parts if style == 'class:md.math']
            self.assertEqual([line.strip() for line in math[-2].splitlines()], rows)
            self.assertEqual(math[-1], inline)
            self.assertNotIn('\\', ''.join(text for _, text in parts))

    def test_angular_impulse_reply(self):
        source = r'''\[
\Delta \mathbf L=\mathbf r\times\mathbf J
\]

其中：

• \(\mathbf r\)：重心到受力点的向量，也就是力臂。
• \(\mathbf J\)：受到的冲量。
• \(\Delta \mathbf L\)：角动量的变化。

再根据转动惯量得到角速度变化：

\[
\Delta\boldsymbol{\omega}=I^{-1}\Delta\mathbf L
\]'''
        record = TextRecord(source, markdown=True)
        parts = list(record.render(enhanced=True))
        self.assertEqual([t.strip() for style, t in parts if style == 'class:md.math'],
                         ['Δ L = r × J', 'r', 'J', 'Δ L', 'Δω = I⁻¹ΔL'])
        self.assertEqual(''.join(t for _, t in record.render(enhanced=False)), source)

    def test_symbol_arguments_and_accents(self):
        for body, expected in [
            (r'\mathbf\omega_1+\bm{\tau}+\boldsymbol\alpha', 'ω₁ + τ + α'),
            (r'\mathit x^2+\mathrm d', 'x² + d'),
            (r'\vec{r}_1+\hat n+\dot{x}+\ddot x+\bar\omega', 'r⃗₁ + n̂ + ẋ + ẍ + ω̄'),
            (r'\vec\mathbf r', 'r⃗'),
            (r'\bm{x+y}^2', '(x + y)²'),
        ]:
            self.assertEqual(list(markdown_fragments(r'\(' + body + r'\)')), [('class:md.math', expected)])
        for body in (r'\mathbf', r'\mathbf ^2', r'\bm\unknown', r'\hat{ab}', r'\vec{x+y}',
                     r'\boxed x', r'\frac a b', r'\mathbf' * 20 + ' x'):
            source = r'\(' + body + r'\)'
            self.assertEqual(list(markdown_fragments(source)), [('', source)])

    def test_numeric_scripts_and_transparent_commands(self):
        for body, expected in [
            (r'\operatorname{Speedup}=\frac{\mathbf{A}_1}{\mathit{B}_{10}}', 'Speedup = A₁ / B₁₀'),
            (r'\boxed{x+y}^{2}', '(x + y)²'),
            (r'a_{-1}+x^{+10}+z_i+T_{\text{Linux}}', 'a₋₁ + x⁺¹⁰ + z_i + T_Linux'),
            (r'\text{C++：75\%}', 'C++：75%'),
        ]:
            self.assertEqual(list(markdown_fragments(r'\(' + body + r'\)')), [('class:md.math', expected)])

    def test_aligned_malformed_or_unsupported_preserves_whole_block(self):
        for content in [r'a&=1\\b&=\unknown{2}', r'\text{a&b}', r'\frac{a\\b}{c}',
                        r'\begin{aligned}x&=2\end{aligned}', r'1\\[oops]2', r'a&&\\\\b',
                        r'a&=75%', r'a&=x^2^3', r'a&=y_{1}_{2}', r'a&=1\\' * 17, 'x&' * 16 + 'y', 'x' * 4096]:
            source = r'\[\begin{aligned}' + content + r'\end{aligned}\]'
            self.assertEqual(list(markdown_fragments(source)), [('', source)])
        for source in [r'\(\begin{aligned}a&=1\end{aligned}\)', r'$$a&b$$',
                       r'$$\begin{aligned}x&=1\end{split}$$', r'$$\begin{cases}a&b\end{cases}$$']:
            self.assertEqual(list(markdown_fragments(source)), [('', source)])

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
