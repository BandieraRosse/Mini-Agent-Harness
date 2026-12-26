"""Read-only Agent Skills. Front matter adapted from ILsoMachine's fork (824cb32)."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys

from .skill_resources import ROOTS, resource_index, skill_file as _file


NAME = r"[a-z0-9]+(?:-[a-z0-9]+)*"
MENTION = re.compile(r"\$((?:(?:workspace|global|system):)?" + NAME + r")(?=\s|$)")
SYSTEM = Path(__file__).resolve().parent / "system_skills"
BUILTINS = ("skill-creator", "skill-installer")
MAX_HEADER = 16_384
MAX_TEXT = 64_000


_SIMPLE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_YAML_SPECIAL_START = frozenset("'\">&*!|%@`[{?-#,]}")
_YAML_BOOL_OR_NULL = {"true", "false", "null", "~"}


def _fast_scalar(raw):
    if not raw:
        return None
    if raw[0] == '"':
        if len(raw) < 2 or raw[-1] != '"':
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return None
        return value if isinstance(value, str) else None
    if raw[0] in _YAML_SPECIAL_START or " #" in raw or ": " in raw or raw.endswith(":"):
        return None
    if raw.lower() in _YAML_BOOL_OR_NULL:
        return None
    if raw[0] in "0123456789+-.":
        return None
    return raw


_YAML_MISS = object()


def _fast_line(raw_line):
    stripped = raw_line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    indent = len(raw_line) - len(raw_line.lstrip(" "))
    key, sep, rest = stripped.partition(":")
    if not sep or not _SIMPLE_KEY.fullmatch(key) or (rest and not rest.startswith(" ")):
        return _YAML_MISS
    scalar = rest.strip()
    if not scalar and not indent:
        return indent, key, {}
    value = _fast_scalar(scalar)
    return (indent, key, value) if value is not None else _YAML_MISS


def _fast_yaml(text):
    """Accept only simple string mappings. Delegate ambiguous syntax to YAML."""
    if not text.replace("\n", "").replace("\r", "").isprintable():
        return None
    result, nested, nested_indent = {}, None, 0
    for raw_line in text.splitlines():
        parsed = _fast_line(raw_line)
        if parsed is None:
            continue
        if parsed is _YAML_MISS:
            return None
        indent, key, value = parsed
        if not indent:
            if nested == {} or key in result:
                return None
            result[key] = value
            nested = value if isinstance(value, dict) else None
            nested_indent = 0
        elif nested is None or nested_indent not in (0, indent) or key in nested:
            return None
        else:
            nested_indent = indent
            nested[key] = value
    return None if nested == {} else result or None


def _yaml(data, *, front_matter=False):
    text = data.decode("utf-8")
    if front_matter and (fast := _fast_yaml(text)) is not None:
        return fast
    from ruamel.yaml import YAML, YAMLError

    try:
        result = YAML(typ="safe", pure=True).load(text)
    except (YAMLError, RecursionError, OverflowError) as exc:
        raise ValueError("Invalid Skill YAML") from exc
    if not isinstance(result, dict):
        raise ValueError("Expected a YAML mapping")
    return result


def _front_matter(stream):
    if stream.readline(MAX_HEADER + 1).decode("utf-8-sig").strip() != "---":
        raise ValueError("Missing SKILL.md front matter")
    block = bytearray()
    while len(block) <= MAX_HEADER:
        line = stream.readline(MAX_HEADER - len(block) + 1)
        if not line:
            break
        if line.rstrip(b" \t\r\n") == b"---":
            return _yaml(block, front_matter=True)
        block.extend(line)
    raise ValueError("Missing or oversized SKILL.md front matter")


@dataclass(frozen=True)
class Skill:
    directory: Path
    description: str
    implicit: bool


def metadata(directory):
    with _file(directory, "SKILL.md").open("rb") as stream:
        header = _front_matter(stream)
    description = header.get("description")
    if (header.get("name") != directory.name or not isinstance(description, str)
            or not description.strip() or len(description) > 1024):
        raise ValueError("Invalid Skill name or description")
    implicit = True
    policy_path = "agents/openai.yaml"
    if (directory / policy_path).exists():
        with _file(directory, policy_path).open("rb") as stream:
            data = stream.read(MAX_HEADER + 1)
        if len(data) > MAX_HEADER:
            raise ValueError("Oversized Skill policy")
        policy = _yaml(data).get("policy", {})
        if not isinstance(policy, dict):
            raise ValueError("Invalid Skill policy")
        implicit = policy.get("allow_implicit_invocation", True)
        if not isinstance(implicit, bool):
            raise ValueError("allow_implicit_invocation must be a boolean")
    return Skill(directory, " ".join(description.split()), implicit)


def instructions(directory, path="SKILL.md"):
    with _file(directory, path).open("rb") as stream:
        if path == "SKILL.md":
            _front_matter(stream)
        data = stream.read(MAX_TEXT + 1)
    if len(data) > MAX_TEXT or b"\x00" in data:
        raise ValueError("Skill files must be UTF-8 text up to 64 KB")
    text = data.decode("utf-8-sig")
    if path == "SKILL.md" and not text.strip():
        raise ValueError("Empty Skill instructions")
    return text


class CatalogWindow:
    """Keep the initial catalog and replay only changes made in this prompt window."""

    def __init__(self, key, library, selected, redact):
        self.key = key
        self.selected = selected
        self._current = library.catalog_rows(selected)
        self.base = redact(encode_catalog(self._current))
        self.changes = []

    def update(self, library, position, redact):
        current = library.catalog_rows(self.selected)
        changed = [row for name, row in current.items() if self._current.get(name) != row]
        removed = sorted(self._current.keys() - current.keys())
        self._current = current
        if changed or removed:
            delta = json.dumps({"added_or_updated": changed, "removed": removed}, ensure_ascii=False)
            self.changes.append((position, redact(delta)))


def encode_catalog(rows):
    return json.dumps(list(rows.values()), ensure_ascii=False) if rows else ""


class SkillLibrary:
    def __init__(self, workspace, *, auto=True):
        self.disabled = set()
        self.allowed = None
        self.auto = auto
        self.workspace = Path(workspace).resolve()
        self.refresh()

    def refresh(self):
        entries = {}
        errors = []
        for name in BUILTINS:
            entries[f"system:{name}"] = metadata(SYSTEM / name)
        for scope, base in (("workspace", self.workspace), ("global", Path.home())):
            root = base / ".agents" / "skills"
            try:
                if not root.is_dir() or root.resolve() != root:
                    continue
                directories = sorted(root.iterdir())
            except (OSError, RuntimeError):
                errors.append(str(root))
                continue
            for directory in directories:
                name = directory.name
                if len(name) > 64 or not re.fullmatch(NAME, name):
                    continue
                try:
                    if directory.is_dir():
                        entries[f"{scope}:{name}"] = metadata(directory)
                except (OSError, RuntimeError, ValueError):
                    errors.append(f"{scope}:{name}")

        self.discovered = entries
        self.apply_filters()
        self.errors = errors

    def apply_filters(self):
        self.entries = {k: v for k, v in self.discovered.items() if k not in self.disabled
                        and (self.allowed is None or k in self.allowed)}

    def list(self, scope=None):
        seen = set()
        for key, skill in self.entries.items():
            source, name = key.split(":")
            if (scope and scope != source) or name in seen:
                continue
            seen.add(name)
            yield name, skill.description, skill.implicit, source

    def key(self, name):
        if ":" in name:
            return name
        if name in BUILTINS:
            return f"system:{name}"
        return f"workspace:{name}" if f"workspace:{name}" in self.entries else f"global:{name}"

    def mentions(self, prompt):
        rest = prompt.lstrip()
        while match := MENTION.match(rest):
            key = self.key(match[1])
            if key in self.entries:
                yield key
            rest = rest[match.end():].lstrip()

    def available(self, selected):
        result = {key: self.entries[key] for key in selected if key in self.entries}
        if self.auto:
            size = 0
            for name, description, implicit, source in self.list():
                if implicit:
                    size += len(name) + len(description) + 20
                    if size > 8000:
                        break
                    key = f"{source}:{name}"
                    result[key] = self.entries[key]
        return result

    def catalog_rows(self, selected):
        return {key: {"name": key, "description": skill.description, "requested": key in selected}
                for key, skill in self.available(selected).items()}

    def catalog(self, selected):
        return encode_catalog(self.catalog_rows(selected))

    def read(self, selected, name, path, offset):
        key = self.key(name)
        skill = self.available(selected).get(key)
        if not skill:
            raise ValueError("Skill unavailable for this task")
        if path != "SKILL.md" and path.split("/")[0] not in ROOTS:
            raise ValueError("Expected SKILL.md or a resource under references/, scripts/, templates/ or assets/")
        text = instructions(skill.directory, path)
        if offset > len(text):
            raise ValueError("Invalid offset or empty Skill instructions")
        end = min(offset + 8000, len(text))
        result = {"ok": True, "name": key, "directory": str(skill.directory), "path": path,
                  "content": text[offset:end], "next_offset": end, "truncated": end < len(text)}
        if path == "SKILL.md" and offset == 0:
            result["resources"], result["resources_truncated"] = resource_index(skill.directory)
        if key.startswith("system:"):
            result["skill_command"] = [sys.executable, str(SYSTEM.parent / "skill_admin.py")]
        return result
