"""A small, deliberately limited Markdown renderer for terminal replies.

Unsupported syntax stays visible. These fragments represent presentation only;
callers keep the original Markdown for sessions and plain output.
"""
from collections.abc import Callable, Iterable, Sequence
import re

from .math_display import math_block, render_math
from .tables import table
from .tool_details import _diff_style


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+)")
_BULLET = re.compile(r"( *)([-+*]|\d{1,9}[.)])([ \t]+)(.*)")
_TASK = re.compile(r"\[([ xX])\](?:[ \t]+|$)")
_QUOTE = re.compile(r"( {0,3})>(?:[ \t]|$)")
_RULE = re.compile(r" {0,3}(?:-{3,}|\*{3,}|_{3,})[ \t]*")
_INLINE = re.compile(
    r"\\\((?P<math>(?:[^\\`]|\\[^()])*)\\\)"
    r"|(?P<br>(?i:<br[ \t]*/?>))"
    r"|\\(?P<escaped>[!-/:-@\[-`{-~])"
    r"|(?<!`)(?P<code>`+)(?!`)(?P<literal>.+?)(?<!`)(?P=code)(?!`)"
    r"|(?<!\*)\*\*(?P<strong>[^\s*](?:[^*]*?[^\s*])?)\*\*(?!\*)"
    r"|(?<![\w*])\*(?P<emphasis>[^\s*`](?:[^*`]*?[^\s*`])?)\*(?![\w*])"
    r"|\[(?P<label>[^\[\]]+)\]\((?P<url>https?://[^\s()]+)\)"
)


def _inline(line, base="", *, list_item=False, cell=False):
    last = 0
    for match in _INLINE.finditer(line):
        if match.start() > last:
            yield base, line[last:match.start()]
        if match["math"] is not None:
            value = render_math(match["math"])
            yield ("class:md.math", value) if value else (base, match[0])
        elif match["br"]:
            yield base, '\n' if cell else match[0]
        elif match["escaped"] is not None:
            yield base, match["escaped"]
        elif match["code"]:
            yield "class:md.code", match["literal"]
        elif match["strong"]:
            strong = "class:md.lead" if list_item and match.start() == 0 else "class:md.strong"
            yield base or strong, match["strong"]
        elif match["emphasis"]:
            yield "class:md.emphasis", match["emphasis"]
        else:
            # Keep the destination visible and copyable; this is not an OSC hyperlink.
            yield "class:md.link", match["label"]
            yield base, f" ({match['url']})"
        last = match.end()
    if last < len(line):
        yield base, line[last:]


def _cells(line):
    text = line.strip().removeprefix('|')
    if text.endswith('|') and not text.endswith(r'\|'):
        text = text[:-1]
    return [part.strip().replace('\t', '    ') for part in re.split(r'(?<!\\)\|', text)]


def _alignment(rule):
    if not rule.endswith(':'):
        return 'left'
    return 'center' if rule.startswith(':') else 'right'


def _table(lines, index, width):
    if index + 1 >= len(lines) or '|' not in lines[index] or lines[index].startswith(('    ', '\t')):
        return
    header, rules = map(_cells, lines[index:index+2])
    if len(header) != len(rules) or not all(re.fullmatch(':?-{3,}:?', rule) for rule in rules):
        return
    alignment = [_alignment(rule) for rule in rules]
    rows = [[list(_inline(value, 'class:md.header', cell=True)) for value in header]]
    end = index + 2
    while end < len(lines) and '|' in lines[end]:
        parts = _cells(lines[end])
        if len(parts) != len(header) or _FENCE.fullmatch(lines[end].rstrip()):
            break
        rows.append([list(_inline(value, cell=True)) for value in parts])
        end += 1
    return end, table(rows, width, alignment)


# A block parser declines with None or owns the complete range [index, next_index).
# Keep the chain immutable: rendering one session must not alter another's rules.
BlockFormat = Callable[[Sequence[str], int, int], tuple[int, Iterable[tuple[str, str]]] | None]
BLOCK_FORMATS: tuple[BlockFormat, ...] = (math_block, _table)


def _block(formats, lines, index, width):
    for parse in formats:
        result = parse(lines, index, width)
        if result is not None:
            if not index < result[0] <= len(lines):
                raise ValueError('Block parser must consume a non-empty range of source lines')
            return result


def markdown_fragments(source, width=100, *, markdown_mode='basic', block_formats=BLOCK_FORMATS):
    """Run ordered block formats outside fences; unmatched lines use inline Markdown."""
    fence = None
    diff = False
    lines = source.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        raw = lines[index]
        line = raw.removesuffix("\n")
        match = _FENCE.fullmatch(line)
        if not fence and not match and (block := _block(block_formats, lines, index, width)):
            index, fragments = block
            yield from fragments
            continue
        index += 1
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = None
            else:
                yield (_diff_style(line) if diff else 'class:md.code'), raw
        elif match and (match[1][0] == "~" or "`" not in match[2]):
            fence = match[1]
            diff = match[2].strip().lower() in ('diff', 'patch')
        else:
            yield from _line(line, raw.endswith("\n"), markdown_mode == 'detailed')


def _list_item(bullet, decorate):
    indent, marker, space, body = bullet.groups()
    unordered = marker in '-+*'
    if decorate and (task := _TASK.match(body)):
        box = '☐' if task[1] == ' ' else '☑'
        marker = box if unordered else marker + space + box
        body = body[task.end():]
        space = ' ' if body else ''
    elif unordered:
        marker = '•'
    yield 'class:md.list', indent + marker + space
    yield from _inline(body, list_item=True)


def _line(line, newline, decorate):
    heading = _HEADING.fullmatch(line)
    bullet = _BULLET.fullmatch(line)
    if heading:
        level = min(len(heading[1]), 3)
        yield from _inline(re.sub(r"[ \t]+#+[ \t]*$", "", heading[2]), f"class:md.h{level}")
    elif line.startswith(("    ", "\t")) and not bullet:
        yield "class:md.code", line
    elif decorate and _RULE.fullmatch(line):
        # UI dividers are stripped from selections; a Markdown rule is content.
        yield 'class:tool.muted', '───'
    elif decorate and (quote := _QUOTE.match(line)):
        yield 'class:tool.muted', quote[1] + '│ '
        yield from _inline(line[quote.end():])
    elif bullet:
        yield from _list_item(bullet, decorate)
    else:
        yield from _inline(line)
    if newline:
        yield "", "\n"
