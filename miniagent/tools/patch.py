"""Parse and apply patch hunks in memory."""
from __future__ import annotations

import re

from ..tool_errors import ToolError


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?\Z")


def _patch_path(header: str, prefix: str) -> str:
    value = header[4:].split("\t", 1)[0]
    if value == "/dev/null":
        raise ToolError("Patch additions/deletions are unsupported; use create_file for additions.")
    if value.startswith(prefix + "/"):
        value = value[2:]
    if not value or value.startswith('"'):
        raise ToolError("Use unquoted workspace-relative patch paths.")
    return value


def _parse_context_patch(patch: str) -> list:
    lines = patch.splitlines()
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ToolError("Context patch requires Begin Patch and End Patch markers.")
    sections = []
    index = 1
    while index < len(lines) - 1:
        header = lines[index]
        if not header.startswith("*** Update File: "):
            raise ToolError("Expected *** Update File: path; only existing files are supported.")
        path = header[len("*** Update File: "):]
        index += 1
        hunks = []
        while index < len(lines) - 1 and lines[index] == "@@":
            index += 1
            body = []
            while index < len(lines) - 1 and lines[index] != "@@" and not lines[index].startswith("*** "):
                line = lines[index]
                if line == "\\ No newline at end of file":
                    if not body or not body[-1][2]:
                        raise ToolError("Misplaced no-newline marker.")
                    operation, text, _ = body[-1]
                    body[-1] = operation, text, False
                elif line and line[0] in " +-":
                    body.append((line[0], line[1:], True))
                else:
                    raise ToolError("Context hunk lines require a space, minus or plus prefix.")
                index += 1
            if not any(operation in " -" for operation, _, _ in body):
                raise ToolError("Each context hunk needs existing lines to locate it uniquely.")
            hunks.append(body)
        if not hunks:
            raise ToolError("Context file section requires @@ and at least one hunk.")
        sections.append((path, hunks))
    if not sections:
        raise ToolError("Patch is empty.")
    return sections


def _locate_context_hunks(content: str, bodies: list) -> list:
    source = [(line.rstrip("\r\n"), line.endswith(("\n", "\r"))) for line in content.splitlines(keepends=True)]
    hunks = []
    cursor = delta = 0
    for body in bodies:
        old = [(text, terminated) for operation, text, terminated in body if operation in " -"]
        positions = []
        for index in range(len(source) - len(old) + 1):
            if source[index:index + len(old)] == old:
                positions.append(index)
                if len(positions) > 1:
                    break
        if len(positions) != 1:
            raise ToolError("Context matched zero or multiple locations; read the file and supply more context.", "PATCH_CONTEXT_MISMATCH")
        position = positions[0]
        if position < cursor:
            raise ToolError("Context hunks overlap or are out of file order.")
        new_count = sum(operation in " +" for operation, _, _ in body)
        new_start = position + delta + (1 if new_count else 0)
        hunks.append((position + 1, len(old), new_start, new_count, body))
        delta += new_count - len(old)
        cursor = position + len(old)
    return hunks


def _parse_patch(patch: str) -> list:
    if not patch.strip():
        raise ToolError("Patch is empty.")
    lines = patch.splitlines()
    sections = []
    index = 0
    while index < len(lines):
        while index < len(lines) and (lines[index].startswith("diff --git ") or lines[index].startswith("index ")):
            index += 1
        if index >= len(lines) or not lines[index].startswith("--- "):
            raise ToolError("Expected unified diff '---' header.")
        old_path = _patch_path(lines[index], "a")
        index += 1
        if index >= len(lines) or not lines[index].startswith("+++ "):
            raise ToolError("Expected unified diff '+++' header.")
        new_path = _patch_path(lines[index], "b")
        if new_path != old_path:
            raise ToolError("Patch renames are unsupported.")
        index += 1
        hunks = []
        while index < len(lines) and lines[index].startswith("@@"):
            match = _HUNK.fullmatch(lines[index])
            if not match:
                raise ToolError("Invalid unified diff hunk header.")
            old_start, old_count, new_start, new_count = (int(value) if value is not None else 1 for value in match.groups())
            index += 1
            body = []
            old_seen = new_seen = 0
            while index < len(lines):
                line = lines[index]
                if line == "\\ No newline at end of file":
                    if not body or not body[-1][2]:
                        raise ToolError("Misplaced no-newline marker.")
                    operation, text, _ = body[-1]
                    body[-1] = (operation, text, False)
                    index += 1
                    continue
                if old_seen == old_count and new_seen == new_count:
                    break
                if not line or line[0] not in " +-":
                    raise ToolError("Invalid or incomplete patch hunk body.")
                operation, text = line[0], line[1:]
                old_seen += operation in " -"
                new_seen += operation in " +"
                if old_seen > old_count or new_seen > new_count:
                    raise ToolError("Patch hunk line counts do not match its header.")
                body.append((operation, text, True))
                index += 1
            if old_seen != old_count or new_seen != new_count or not body:
                raise ToolError("Patch hunk line counts do not match its header.")
            hunks.append((old_start, old_count, new_start, new_count, body))
        if not hunks:
            raise ToolError("Patch file section has no hunks.")
        sections.append((new_path, hunks))
    return sections


def _apply_hunks(content: str, hunks: list) -> str:
    source = content.splitlines(keepends=True)
    output = []
    cursor = 0
    newline = _newline(content)
    for old_start, old_count, new_start, new_count, body in hunks:
        position = old_start if old_count == 0 else old_start - 1
        new_position = new_start if new_count == 0 else new_start - 1
        if position < cursor or position > len(source) or (old_count and old_start < 1):
            raise ToolError("Patch hunks overlap or use invalid source line numbers.")
        output.extend(source[cursor:position])
        if new_position != len(output):
            raise ToolError("Patch new line numbers do not match the resulting file.")
        cursor = position
        for operation, text, terminated in body:
            if operation in " -":
                if cursor >= len(source):
                    raise ToolError("Patch refers past the end of the file.", "PATCH_CONTEXT_MISMATCH")
                current = source[cursor]
                actual_terminated = current.endswith(("\n", "\r"))
                if current.rstrip("\r\n") != text or actual_terminated != terminated:
                    raise ToolError(f"Patch context does not match at line {cursor + 1}; read the file again.", "PATCH_CONTEXT_MISMATCH")
                cursor += 1
                if operation == " ":
                    output.append(current)
            elif operation == "+":
                output.append(text + (newline if terminated else ""))
    output.extend(source[cursor:])
    if any(not line.endswith(("\n", "\r")) for line in output[:-1]):
        raise ToolError("A no-newline marker may only describe the final line of a file.")
    return "".join(output)


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"
