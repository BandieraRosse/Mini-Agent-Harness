"""Packaged policy text. Dynamic environment and wire formats stay in code."""
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=8)
def instruction(name):
    return (Path(__file__).with_name("prompts") / f"{name}.md").read_text(encoding="utf-8").rstrip()


_OPTIONAL_SECTIONS = {
    "MiniAgent features": {"read_skill"},
    # Historical headings are still filtered when benchmarking old prompts.
    "Session collaboration": {"send_message", "list_sessions"},
    "Planning": {"update_plan"},
    "Skills": {"read_skill"},
    "Editing": {"write_file", "edit_file"},
    "Background tasks": {"run_command"},
    "Web sources": {"web_search", "web_fetch"},
    "Context and recovery": {"read_history", "read_tool_result"},
}


def active_instructions(fixed, schemas):
    """Filter only the packaged prefix. Never interpret headings from project files."""
    messages = list(fixed)
    original = instruction("instructions")
    if not messages or not messages[0].get("content", "").startswith(original):
        return messages
    names = {s.get("function", {}).get("name") for s in schemas}
    sections = original.split("\n## ")
    selected = [sections[0]]
    for section in sections[1:]:
        tools = _OPTIONAL_SECTIONS.get(section.partition("\n")[0])
        if not tools or names.intersection(tools):
            selected.append(section)
    content = "\n## ".join(selected).rstrip() + messages[0]["content"][len(original):]
    messages[0] = {**messages[0], "content": content}
    return messages


def runtime_notice(message):
    """Display the exact instruction stored with this observation, including after resume."""
    return f"{message['runtime_notice']}\n发送给模型的提示原文\n{message['content']}"


def active_messages(session, tools):
    active = session.active_messages()
    if changes := getattr(tools, "skill_catalog_changes", None):
        # Compaction can change the length of the prefix relative to the archive.
        shift = len(active) - len(session.messages)
        for position, delta in reversed(changes()):
            active.insert(position + shift, {"role": "user", "content":
                          "MiniAgent runtime: Available Skills changes (metadata only): " + delta})
    return active


def fixed_messages(fixed, tools):
    messages = active_instructions(fixed, tools.schemas)
    catalog_fn = getattr(tools, "base_skill_catalog", None) or getattr(tools, "skill_catalog", None)
    if getattr(tools, "skills", None) and catalog_fn and (catalog := catalog_fn()):
        messages.append({"role": "system", "content": "Available Skills (metadata only): " + catalog})
    return messages


def collect_turn_skills(tools, session, prompt):
    skills = getattr(tools, "skills", None)
    if not skills:
        return []
    turn = session.data["active_turn"]
    allowed = getattr(tools, "_allowed", lambda _: True)("read_skill")
    requested = []
    seen = set()
    for key in skills.mentions(prompt):
        if key not in turn.setdefault("skills", []):
            turn["skills"].append(key)
        if allowed and key in skills.entries and key not in seen:
            seen.add(key)
            requested.append({"name": key, "description": session.redact(skills.entries[key].description)})
    return requested


def inject_sudo_notice(messages, tools, fits):
    notice_fn = getattr(tools, "sudo_notice", None)
    if not notice_fn or not (note := notice_fn()):
        return
    notice = {"role": "user", "content": "MiniAgent runtime: " + note}
    if fits([*messages, notice]):
        messages.append(notice)
