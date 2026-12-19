"""Build only the fixed context needed at startup; files are read on demand."""

import platform
from pathlib import Path

from .config import user_directory
from .prompts import instruction
from .processes import shell_description
from .storage import workspace_root

MAX_INSTRUCTIONS_BYTES = 64_000
PROJECT_INSTRUCTION_FILES = ("AGENTS.override.md", "AGENTS.md", "Agent.md")
LOCAL_INSTRUCTION_FILE = "AGENTS.local.md"


def _load_instruction_file(path, *, label, boundary, remaining, seen):
    if not path.is_file():
        return None, remaining
    resolved = path.resolve()
    if resolved.parent != boundary:
        raise ValueError(f"Project instructions must remain inside {boundary.name}: {label}")
    if resolved in seen:
        return None, remaining
    size = resolved.stat().st_size
    if size > remaining:
        raise ValueError(f"{label} exceeds {MAX_INSTRUCTIONS_BYTES // 1000} KB project instruction budget.")
    seen.add(resolved)
    content = resolved.read_text(encoding="utf-8-sig")
    return (label, content), remaining - size


def _instruction_messages(workspace):
    messages = []
    remaining = MAX_INSTRUCTIONS_BYTES
    seen = set()
    user_dir = user_directory().resolve()
    global_entry, remaining = _load_instruction_file(
        user_dir / "AGENTS.md",
        label="Global instructions (AGENTS.md)",
        boundary=user_dir,
        remaining=remaining,
        seen=seen,
    )
    if global_entry is not None:
        label, content = global_entry
        messages.append({"role": "system", "content": f"{label}:\n{content}"})
    for filename in PROJECT_INSTRUCTION_FILES:
        entry, remaining = _load_instruction_file(
            workspace / filename,
            label=filename,
            boundary=workspace,
            remaining=remaining,
            seen=seen,
        )
        if entry is not None:
            label, content = entry
            messages.append({"role": "system", "content": f"Project instructions ({label}):\n{content}"})
            break
    local_entry, remaining = _load_instruction_file(
        workspace / LOCAL_INSTRUCTION_FILE,
        label=LOCAL_INSTRUCTION_FILE,
        boundary=workspace,
        remaining=remaining,
        seen=seen,
    )
    if local_entry is not None:
        label, content = local_entry
        messages.append({"role": "system", "content": f"Project local instructions ({label}):\n{content}"})
    return messages


def fixed_messages(workspace):
    workspace = Path(workspace).resolve()
    instructions = instruction("instructions")
    shell = shell_description()
    environment = (
        f"Workspace: {workspace}\nOS: {platform.platform()}\nShell: {shell}\n"
        f"MiniAgent source: {Path(__file__).resolve().parent}\n"
        f"Preferences: {user_directory() / 'config.json'}\n"
        f"MiniAgent data for this workspace: {workspace_root(workspace)}\n"
        "sessions/ holds .json checkpoints and any newer .jsonl entries. "
        "logs/compact.log records compaction.\n"
        "Resolve file paths and command cwd from the workspace root. "
        "Shell commands are not sandboxed. Background jobs belong to this process only."
    )
    messages = [{"role": "system", "content": instructions + "\n\n" + environment}]
    messages.extend(_instruction_messages(workspace))
    return messages
