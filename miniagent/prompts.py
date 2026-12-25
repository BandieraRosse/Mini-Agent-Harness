"""Packaged policy text. Dynamic environment and wire formats stay in code."""
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=8)
def instruction(name):
    return (Path(__file__).with_name("prompts") / f"{name}.md").read_text(encoding="utf-8").rstrip()


_OPTIONAL_SECTIONS = {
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
    content = "\n## ".join(selected) + messages[0]["content"][len(original):]
    messages[0] = {**messages[0], "content": content}
    return messages


def runtime_notice(message):
    """Display the exact instruction stored with this observation, including after resume."""
    return f"{message['runtime_notice']}\n发送给模型的提示原文\n{message['content']}"
