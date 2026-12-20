"""Translate the optional Responses custom patch wire format at the API boundary."""
from functools import lru_cache
from importlib.resources import files
import json


@lru_cache(maxsize=1)
def patch_grammar():
    return files("miniagent").joinpath("assets", "tools", "apply_patch.lark").read_text(encoding="utf-8")


def response_tool(config, function, grammar):
    if config.native_search and function["name"] == "web_search":
        return {"type": config.native_search_tool}
    if grammar and function["name"] == "apply_patch":
        return {"type": "custom", "name": "apply_patch",
                "description": "Edit existing files. Write the full context patch directly, without JSON. "
                               "Use exact anchors and unique context. Use create_file for new files.",
                "format": {"type": "grammar", "syntax": "lark", "definition": patch_grammar()}}
    return {"type": "function", "strict": False, **function}


def patch_arguments(text):
    return json.dumps({"patch": text}, ensure_ascii=False)


def project_call(item):
    kind, call_id, name = item["type"], item.get("call_id"), item.get("name")
    if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
        raise ValueError("Responses API returned incomplete function metadata")
    wire = {"type": kind, "call_id": call_id, "name": name}
    if kind == "custom_tool_call":
        if name != "apply_patch" or not isinstance(item.get("input"), str):
            raise ValueError("Invalid custom patch call")
        wire["input"] = item["input"]
        arguments = patch_arguments(item["input"])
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
            if grammar:
                custom.add(item["call_id"])
            else:
                item = {"type": "function_call", "name": item["name"], "call_id": item["call_id"],
                        "arguments": patch_arguments(item["input"])}
        elif item["type"] == "function_call_output" and item["call_id"] in custom:
            item = {**item, "type": "custom_tool_call_output"}
        yield item
