"""Bounded discovery and link checks for Skill-local resources."""

from collections import deque
from itertools import islice
import os
from pathlib import Path
import re
from urllib.parse import unquote

from .security import protected_path


ROOTS = ("references", "scripts", "assets", "templates")
MAX_PATHS = 32
MAX_PATH_CHARS = 2048
MAX_SCAN = 256


def _valid_part(part):
    return bool(part and not part.startswith(".") and "\\" not in part and ":" not in part
                and part.isprintable() and not protected_path((part,)))


def skill_file(directory, relative):
    parts = relative.split("/")
    if not all(map(_valid_part, parts)):
        raise ValueError("Invalid Skill resource path")
    path = directory.joinpath(*parts)
    if path.resolve() != path or not path.is_file():
        raise ValueError("Skill file missing or linked outside its location")
    return path


def _entries(folder, limit):
    if folder.is_symlink() or folder.resolve() != folder:
        return []
    with os.scandir(folder) as entries:
        return sorted(islice(entries, limit + 1), key=lambda item: item.name)


def resource_index(directory):
    """Walk only the resource roots. Limit work even if most entries are filtered."""
    pending = deque(directory / root for root in ROOTS)
    paths = []
    remaining, chars, partial = MAX_SCAN, MAX_PATH_CHARS, False
    while pending:
        folder = pending.popleft()
        try:
            for entry in _entries(folder, remaining):
                if remaining == 0:
                    return paths, True
                remaining -= 1
                if not _valid_part(entry.name) or entry.is_symlink():
                    continue
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif entry.is_file(follow_symlinks=False) and path.resolve() == path:
                    relative = path.relative_to(directory).as_posix()
                    if len(paths) == MAX_PATHS or len(relative) > chars:
                        return paths, True
                    paths.append(relative)
                    chars -= len(relative)
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError):
            partial = True
    return paths, partial


_FENCE = re.compile(r"^ {0,3}([`]{3,}|~{3,})")
_LINK = re.compile(r'\]\(\s*(?:<([^>]+)>|((?:[^\s()]|\([^\s()]*\))+))(?=\s|\))')


def _links(text):
    fence = ""
    for line in text.splitlines():
        if match := _FENCE.match(line):
            marker = match[1]
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not line[match.end():].strip():
                fence = ""
            continue
        if fence or line.startswith(("    ", "\t")):
            continue
        for link in _LINK.finditer(re.sub(r"`[^`]*`", "", line)):
            target = (link[1] or link[2]).split("#", 1)[0].split("?", 1)[0]
            path = unquote(target).removeprefix("./")
            if path.partition("/")[0] in ROOTS:
                yield path


def unavailable_links(directory, text):
    """Check explicit Markdown destinations only, without opening any resource."""
    for path in dict.fromkeys(_links(text)):
        try:
            skill_file(directory, path)
        except (ValueError, OSError, RuntimeError):
            yield path
