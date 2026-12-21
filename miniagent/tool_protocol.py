"""Translate Responses freeform edits at the API boundary, never in the executor."""
from functools import lru_cache
from importlib.resources import files
import json
import re


@lru_cache(maxsize=1)
def patch_grammar():
    return files("miniagent").joinpath("assets", "tools", "apply_patch.lark").read_text(encoding="utf-8")


def create_grammar():
    return r'''start: "*** Create File: " PATH NEWLINE CONTENT?
PATH: /[ \t]*[^ \t\r\n][^\r\n]*/
NEWLINE: /\r?\n/
CONTENT: /[\s\S]+/
'''


def repair_grammar():
    return (r'''start: "*** Repair Patch: " ID "\n" patch
ID: /[0-9a-f]{16}/
''' + patch_grammar().replace("start:", "patch:", 1))


def parse_create(text):
    header, newline, body = text.partition("\n")
    path = header.removesuffix("\r").removeprefix("*** Create File: ")
    if not newline or not header.startswith("*** Create File: ") or not path.strip() or "\r" in path:
        raise ValueError("Invalid create_file header")
    return {"path": path, "content": body}


def parse_repair(text):
    header, _, body = text.partition("\n")
    match = re.fullmatch(r"\*\*\* Repair Patch: ([0-9a-f]{16})", header)
    if not match or not body:
        raise ValueError("Invalid repair_patch header or missing patch")
    return {"patch_id": match[1], "patch": body}


PATCH_LINES = (
    "Requires existing lines. For zero-byte files use replace_text with initialize_empty=true. "
    "Match uniquely after the optional @@ anchor line. Prefix blank lines too (space, + or -). "
    "For a final line without LF, follow it with a separate `\\ No newline at end of file` line "
    "on each affected side."
)


CUSTOM_TOOLS = {
    "apply_patch": (patch_grammar, lambda text: {"patch": text},
                    "Edit existing files with a full context patch. Use create_file for new files. " + PATCH_LINES),
    "create_file": (create_grammar, parse_create,
                    "Create a new UTF-8 file and parents, including outside workspace. No overwrite. "
                    "First line: *** Create File: <path> then newline and exact file content. No end marker or + prefix."),
    "repair_patch": (repair_grammar, parse_repair,
                     "Only after PATCH_CONTEXT_MISMATCH. First line: *** Repair Patch: <patch_id> then newline "
                     "and a context patch containing only failed hunks in original order per file."),
}


def response_tool(config, function, grammar):
    if config.native_search and function["name"] == "web_search":
        return {"type": config.native_search_tool}
    if function["name"] in grammar:
        definition, _, description = CUSTOM_TOOLS[function["name"]]
        return {"type": "custom", "name": function["name"],
                "description": description + " Write raw text, without JSON or Markdown fences.",
                "format": {"type": "grammar", "syntax": "lark", "definition": definition()}}
    return {"type": "function", "strict": False, **function}


def custom_arguments(name, text, *, preview=False):
    if not isinstance(name, str) or name not in CUSTOM_TOOLS or not isinstance(text, str):
        raise ValueError("Invalid custom tool call")
    try:
        args = CUSTOM_TOOLS[name][1](text)
    except ValueError:
        if not preview:
            raise
        return "{}"  # A streaming header can still be incomplete.
    return json.dumps(args, ensure_ascii=False)


def project_call(item):
    kind, call_id, name = item["type"], item.get("call_id"), item.get("name")
    if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
        raise ValueError("Responses API returned incomplete function metadata")
    wire = {"type": kind, "call_id": call_id, "name": name}
    if kind == "custom_tool_call":
        arguments = custom_arguments(name, item.get("input"))
        wire["input"] = item["input"]
    else:
        arguments = item.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False)
        if not isinstance(arguments, str):
            raise ValueError("Responses API returned invalid function arguments")
        wire["arguments"] = arguments
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}, wire


def replay_items(items, grammar):
    """Convert both sides together when the endpoint no longer accepts custom tools."""
    custom = set()
    for item in items:
        if item["type"] == "custom_tool_call":
            if item["name"] in grammar:
                custom.add(item["call_id"])
            else:
                item = {"type": "function_call", "name": item["name"], "call_id": item["call_id"],
                        "arguments": custom_arguments(item["name"], item["input"])}
        elif item["type"] == "function_call_output" and item["call_id"] in custom:
            item = {**item, "type": "custom_tool_call_output"}
        yield item
