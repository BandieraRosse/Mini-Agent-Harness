"""Read-only Agent Skills. Front matter adapted from ILsoMachine's fork (824cb32)."""

from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys


NAME = r"[a-z0-9]+(?:-[a-z0-9]+)*"
MENTION = re.compile(r"\$((?:(?:workspace|global|system):)?" + NAME + r")(?=\s|$)")
SYSTEM = Path(__file__).resolve().parent / "system_skills"
BUILTINS = ("skill-creator", "skill-installer")
MAX_HEADER = 16_384
MAX_TEXT = 64_000


def _yaml(data):
    from ruamel.yaml import YAML, YAMLError

    try:
        result = YAML(typ="safe", pure=True).load(data.decode("utf-8"))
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
            return _yaml(block)
        block.extend(line)
    raise ValueError("Missing or oversized SKILL.md front matter")


def _file(directory, relative):
    parts = relative.split("/")
    if ("\\" in relative or ":" in relative or any(not part or part.startswith(".") for part in parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in relative)):
        raise ValueError("Invalid Skill resource path")
    path = directory.joinpath(*parts)
    if path.resolve() != path or not path.is_file():
        raise ValueError("Skill file missing or linked outside its location")
    return path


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
        self.entries = {k: v for k, v in entries.items() if k not in self.disabled
                        and (self.allowed is None or k in self.allowed)}
        self.errors = errors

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

    def catalog(self, selected):
        rows = [{"name": key, "description": skill.description, "requested": key in selected}
                for key, skill in self.available(selected).items()]
        return json.dumps(rows, ensure_ascii=False) if rows else ""

    def read(self, selected, name, path, offset):
        key = self.key(name)
        skill = self.available(selected).get(key)
        if not skill:
            raise ValueError("Skill unavailable for this task")
        if path != "SKILL.md" and path.split("/")[0] not in {"references", "scripts", "assets", "templates"}:
            raise ValueError("Expected SKILL.md or a resource under references/, scripts/, templates/ or assets/")
        text = instructions(skill.directory, path)
        if offset > len(text):
            raise ValueError("Invalid offset or empty Skill instructions")
        end = min(offset + 8000, len(text))
        result = {"ok": True, "name": key, "directory": str(skill.directory), "path": path,
                  "content": text[offset:end], "next_offset": end, "truncated": end < len(text)}
        if key.startswith("system:"):
            result["skill_command"] = [sys.executable, str(SYSTEM.parent / "skill_admin.py")]
        return result
