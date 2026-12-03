"""A small, deliberately limited Markdown renderer for terminal replies.

Unsupported syntax stays visible. These fragments represent presentation only;
callers keep the original Markdown for sessions and plain output.
"""
import re


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(.+)")
_BULLET = re.compile(r"( *)([-+*]|\d{1,9}[.)])([ \t]+)(.*)")
_INLINE = re.compile(
    r"\\(?P<escaped>[!-/:-@\[-`{-~])"
    r"|(?<!`)(?P<code>`+)(?!`)(?P<literal>.+?)(?<!`)(?P=code)(?!`)"
    r"|(?<!\*)\*\*(?P<strong>[^\s*](?:[^*]*?[^\s*])?)\*\*(?!\*)"
    r"|\[(?P<label>[^\[\]]+)\]\((?P<url>https?://[^\s()]+)\)"
)


def _inline(line, base=""):
    last = 0
    for match in _INLINE.finditer(line):
        if match.start() > last:
            yield base, line[last:match.start()]
        if match["escaped"] is not None:
            yield base, match["escaped"]
        elif match["code"]:
            yield "class:md.code", match["literal"]
        elif match["strong"]:
            yield "class:heading", match["strong"]
        else:
            # Keep the destination visible and copyable; this is not an OSC hyperlink.
            yield "class:md.link", match["label"]
            yield base, f" ({match['url']})"
        last = match.end()
    if last < len(line):
        yield base, line[last:]


def markdown_fragments(source):
    """Render basic block syntax and single-line inline markup."""
    fence = None
    for raw in source.splitlines(keepends=True):
        line = raw.removesuffix("\n")
        newline = "\n" if raw.endswith("\n") else ""
        match = _FENCE.fullmatch(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = None
            else:
                yield "class:md.code", raw
            continue
        if match and (match[1][0] == "~" or "`" not in match[2]):
            fence = match[1]
            continue
        heading = _HEADING.fullmatch(line)
        bullet = _BULLET.fullmatch(line)
        if heading:
            yield from _inline(re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]), "class:heading")
        elif line.startswith(("    ", "\t")) and not bullet:
            yield "class:md.code", line
        elif bullet:
            marker = "•" if bullet[2] in "-+*" else bullet[2]
            yield "class:tool.muted", bullet[1] + marker + bullet[3]
            yield from _inline(bullet[4])
        else:
            yield from _inline(line)
        if newline:
            yield "", newline
