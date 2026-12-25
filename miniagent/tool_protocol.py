"""Translate Responses API tool schemas and legacy custom_tool_call replay items."""
import json
import re


CUSTOM_TOOLS = {}


def _legacy_custom_arguments(name, text):
    """Best-effort conversion for archived Responses custom_tool_call items during resume."""
    raw = text if isinstance(text, str) else ""
    if name == "apply_patch":
        return json.dumps({"patch": raw}, ensure_ascii=False)
    if name == "create_file":
        header, newline, body = raw.partition("\n")
        path = header.removesuffix("\r").removeprefix("*** Create File: ")
        if newline and header.startswith("*** Create File: ") and path.strip() and "\r" not in path:
            return json.dumps({"path": path, "content": body}, ensure_ascii=False)
    if name == "repair_patch":
        header, _, body = raw.partition("\n")
        match = re.fullmatch(r"\*\*\* Repair Patch: ([0-9a-f]{16})", header)
        if match and body:
            return json.dumps({"patch_id": match[1], "patch": body}, ensure_ascii=False)
    return json.dumps({"input": raw}, ensure_ascii=False)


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


def project_call(item, *, allow_legacy_custom=False):
    kind, call_id, name = item["type"], item.get("call_id"), item.get("name")
    if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
        raise ValueError("Responses API returned incomplete function metadata")
    wire = {"type": kind, "call_id": call_id, "name": name}
    if kind == "custom_tool_call":
        if name in CUSTOM_TOOLS:
            arguments = custom_arguments(name, item.get("input"))
        elif allow_legacy_custom:
            arguments = _legacy_custom_arguments(name, item.get("input"))
        else:
            raise ValueError("Invalid custom tool call")
        wire["input"] = item.get("input", "")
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
                raw = item.get("input")
                args = (custom_arguments(item["name"], raw)
                        if item["name"] in CUSTOM_TOOLS and isinstance(raw, str)
                        else _legacy_custom_arguments(item.get("name"), raw))
                item = {"type": "function_call", "name": item["name"], "call_id": item["call_id"],
                        "arguments": args}
        elif item["type"] == "function_call_output" and item["call_id"] in custom:
            item = {**item, "type": "custom_tool_call_output"}
        yield item
