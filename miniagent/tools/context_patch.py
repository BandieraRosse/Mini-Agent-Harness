"""Parse context patches with source locations. No filesystem access."""
from dataclasses import dataclass

from ..tool_errors import tool_failure

UPDATE = "*** Update File: "
EOF = "*** End of File"


@dataclass
class Hunk:
    line: int
    anchor: str
    body: list
    eof: bool = False


class PatchSyntax(ValueError):
    def __init__(self, message, line, path="", hunk=0, text=""):
        where = f"{path} hunk {hunk}, " if path else ""
        super().__init__(f"{where}patch line {line}: {message}")
        self.result = tool_failure("PATCH_SYNTAX_ERROR", str(self), patch_line=line,
                                   path=path, hunk=hunk, offending_line=text,
                                   files_modified=False)


def _body(lines, index, path, number):
    header = lines[index]
    hunk = Hunk(index + 1, header[3:], [])
    if header != "@@" and not (header.startswith("@@ ") and header[3:].strip()):
        raise PatchSyntax("Expected @@ or @@ anchor.", index + 1, path, number, header)
    index += 1
    while index < len(lines) - 1:
        line = lines[index]
        if line == EOF:
            hunk.eof = True
            index += 1
            break
        if line.startswith(("@@", "*** ")):
            break
        if line == "\\ No newline at end of file":
            if not hunk.body or not hunk.body[-1][2]:
                raise PatchSyntax("Misplaced no-newline marker.", index + 1, path, number, line)
            op, text, _ = hunk.body[-1]
            hunk.body[-1] = op, text, False
        elif not line or line[0] in " +-":
            hunk.body.append((line[:1] or " ", line[1:], True))
        else:
            raise PatchSyntax("Prefix context with space, additions with +, deletions with -.",
                              index + 1, path, number, line)
        index += 1
    if not any(op in " -" for op, _, _ in hunk.body):
        raise PatchSyntax("Include existing lines for unique matching. Use create_file for new paths or "
                          "replace_text with initialize_empty=true for zero-byte files.", hunk.line, path, number)
    return hunk, index


def _envelope(patch):
    lines = patch.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    while lines and not lines[-1].strip():
        lines.pop()
    if start >= len(lines) or lines[start] != "*** Begin Patch":
        raise PatchSyntax("Expected *** Begin Patch.", start + 1)
    for number, line in enumerate(lines, 1):
        if line.startswith("*** End Patch") and line != "*** End Patch":
            error = PatchSyntax("Unexpected characters after *** End Patch.", number, text=line)
            error.result["expected"] = "*** End Patch"
            raise error
        if line == "*** End Patch" and number < len(lines):
            raise PatchSyntax("Unexpected content after *** End Patch.", number + 1, text=lines[number])
    if lines[-1] != "*** End Patch":
        raise PatchSyntax("Missing *** End Patch. Check for truncation.", len(lines) + 1)
    return lines, start


def parse_context(patch):
    lines, start = _envelope(patch)
    sections = {}
    index = start + 1
    while index < len(lines) - 1:
        header = lines[index]
        path = header[len(UPDATE):]
        if not header.startswith(UPDATE) or not path.strip() or path in sections:
            raise PatchSyntax("Expected a unique *** Update File: path.", index + 1, text=header)
        index += 1
        hunks = sections[path] = []
        while index < len(lines) - 1 and not lines[index].startswith(UPDATE):
            hunk, index = _body(lines, index, path, len(hunks) + 1)
            hunks.append(hunk)
        if not hunks:
            raise PatchSyntax("Missing @@ hunk.", index + 1, path, 1)
    if not sections:
        raise PatchSyntax("Patch is empty.", index + 1)
    return sections
