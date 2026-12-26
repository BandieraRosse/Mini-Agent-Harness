"""Small, bounded workspace tools for single-session file edits.

Path checks help avoid accidents. Shell commands still run with the user's own
permissions: this module is not a security sandbox.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Callable

from ..tool_errors import ToolError, tool_failure
from ..budget import EDIT_TOOLS
from ..edit_recovery import edit_result
from ..change_tracker import ChangeTracker


from .files import MAX_FILE_BYTES, READ_FILE_DEFAULT_LIMIT, READ_FILE_MAX_LIMIT, FileTools, _bounded_text, _protected
from .search import SearchTools
from .shell import ShellTools
from .web import WebTools
from ..rag.tools import CORPUS_SCHEMAS, CorpusTools, READ
from .vision import VisionTools
from .messaging import MessagingTools


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": required, "additionalProperties": False}}}


_OPTIONAL_EMPTY_DEFAULTS = {
    "list_directory": ("path",),
    "find_files": ("path", "pattern"),
    "search_text": ("path", "include_glob"),
    "run_command": ("cwd",),
}
_INT_MAX_CLAMPS = {
    ("run_command", "yield_time_ms"): 60_000,
    ("search_text", "context_lines"): 5,
    ("search_text", "limit"): 200,
}


def _normalize_edit_file(result):
    if "edits" not in result and "old_text" in result and "new_text" in result:
        result["edits"] = [{"old_text": result.pop("old_text"), "new_text": result.pop("new_text")}]
    elif isinstance(result.get("edits"), str):
        try:
            result["edits"] = json.loads(result["edits"])
        except ValueError as exc:
            raise ToolError("edits must be a JSON array of {old_text, new_text} objects.") from exc


def _normalize_search_text(result):
    if "query" not in result and "queries" not in result and isinstance(result.get("pattern"), str):
        result["query"] = result.pop("pattern")
    if isinstance(result.get("queries"), str):
        try:
            result["queries"] = json.loads(result["queries"])
        except ValueError as exc:
            raise ToolError("queries must be a JSON array of search strings.") from exc
    if isinstance(result.get("queries"), list) and result["queries"] and result.get("query") == "":
        result.pop("query", None)


def normalize_arguments(name, arguments, spec):
    """Accept provider placeholders without changing the archived call."""
    if not isinstance(arguments, dict):
        raise ToolError("Tool arguments must be an object.")
    result = arguments.copy()
    for key in spec["properties"].keys() - set(spec["required"]):
        if arguments.get(key) is None:
            result.pop(key, None)
    for key in _OPTIONAL_EMPTY_DEFAULTS.get(name, ()):
        value = result.get(key)
        if isinstance(value, str) and not value.strip():
            result.pop(key, None)
    if name == "edit_file":
        _normalize_edit_file(result)
    elif name == "search_text":
        _normalize_search_text(result)
    elif name == "poll_command" and type(result.get("wait_for_completion")) is bool:
        result.setdefault("wait", "completion" if result.pop("wait_for_completion") else "output")
    for (tool, key), upper in _INT_MAX_CLAMPS.items():
        if name == tool and type(result.get(key)) is int:
            result[key] = min(result[key], upper)
    return result


def _validate_bounds(key, value, rule):
    if type(value) is float and not math.isfinite(value):
        raise ToolError(f"{key} must be finite.")
    if "exclusiveMinimum" in rule and value <= rule["exclusiveMinimum"]:
        raise ToolError(f"{key} must be greater than {rule['exclusiveMinimum']}.")
    if "minimum" in rule and value < rule["minimum"]:
        raise ToolError(f"{key} must be at least {rule['minimum']}.")
    if "maximum" in rule and value > rule["maximum"]:
        raise ToolError(f"{key} must be at most {rule['maximum']}.")


def _string(description: str) -> dict:
    return {"type": "string", "description": description}


OUTPUT_MODE = {"type": "string", "enum": ["page", "head", "tail", "head_tail"],
               "description": "page + offset reads logs"}
OUTPUT_BUDGET = {"type": "integer", "minimum": 256, "maximum": 65536,
                 "description": "Max bytes (default 2k/16k/24k)"}
EDIT_ITEM = {"type": "object", "additionalProperties": False, "required": ["old_text", "new_text"],
             "properties": {"old_text": _string("Unique text to replace"),
                            "new_text": {"type": "string"}}}


PLAN_STATUSES = ["pending", "in_progress", "completed"]
PLAN_ITEM = {"type": "object", "additionalProperties": False, "required": ["step", "status"],
             "properties": {"step": {"type": "string", "minLength": 1, "maxLength": 160},
                            "status": {"type": "string", "enum": PLAN_STATUSES}}}
SCHEMAS = [
    _schema("list_sessions", "Other active sessions in this workspace and recent edits.", {}, []),
    _schema("send_message", "Queue a peer note (no secrets; queued != read).",
            {"target": _string("Session ID or unique prefix"),
             "message": {"type": "string", "minLength": 1, "maxLength": 2000}}, ["target", "message"]),
    _schema("update_plan", "Show current plan (<=1 in_progress). Skip routine tasks.",
            {"plan": {"type": "array", "items": PLAN_ITEM, "minItems": 1, "maxItems": 12},
             "explanation": {**_string("Reason for change"), "maxLength": 400}}, ["plan"]),
    *CORPUS_SCHEMAS,
    _schema("web_search", "Search public web (short public queries only; no secrets or private code).",
            {"query": _string("Focused query (<=512 chars); prefer domains over site:"),
             "category": {"type": "string", "enum": ["auto", "news"],
                          "description": "news downranks generic pages; verify dates via web_fetch"},
             "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
             "domains": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10}},
            ["query"]),
    _schema("web_fetch", "Fetch public HTTP(S) text (no credentials). Page via next_offset.",
            {"url": _string("Public HTTP(S) URL"),
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 24000}}, ["url"]),
    _schema("read_skill", "Read a catalog Skill's SKILL.md or resource. Page via next_offset.",
            {"name": _string("Scoped skill name"),
             "path": _string("Default SKILL.md or relative resource"),
             "offset": {"type": "integer", "minimum": 0}}, ["name"]),
    _schema("read_history", "Read an archived session message by 1-based ID.",
            {"id": {"type": "integer", "minimum": 1},
             "offset": {"type": "integer", "minimum": 0, "description": "Char offset"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 24000}}, ["id"]),
    _schema("read_tool_result", "Page an archived tool result by result_ref.",
            {"tool_call_id": _string("Call ID / result_ref"),
             "offset": {"type": "integer", "minimum": 0, "description": "Char offset"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 24000}}, ["tool_call_id"]),
    _schema("list_directory", "List directory entries.",
            {"path": _string("Dir, default '.'"),
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []),
    _schema("find_files", "Find workspace files by glob.",
            {"pattern": _string("Glob ('**' spans dirs; default '*')"),
             "path": _string("Dir, default '.'"),
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []),
    _schema("search_text", "Search text (case-sensitive). Pass query or queries; regex uses query only.",
            {"regex": {"type": "boolean", "description": "Python re per line (default false)"},
             "query": _string("Literal or regex"), "path": _string("File or dir, default '.'"),
             "queries": {"type": "array", "items": {"type": "string", "maxLength": 4096},
                         "minItems": 1, "maxItems": 16, "description": "Literal terms in one scan"},
             "case_sensitive": {"type": "boolean"},
             "include_glob": _string("Include glob, default '*'"),
             "exclude_glob": _string("Exclude glob"),
             "context_lines": {"type": "integer", "minimum": 0, "maximum": 5},
             "files_only": {"type": "boolean", "description": "Paths only"},
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []),
    _schema("read_file", "Read line-numbered UTF-8 text (.miniagent/logs/compact.log allowed). Page via next_offset/next_column.",
            {"path": {"type": "string"},
             "offset": {"type": "integer", "minimum": 1, "description": "1-based start line"},
             "limit": {"type": "integer", "minimum": 1, "maximum": READ_FILE_MAX_LIMIT,
                       "description": f"Max lines (default {READ_FILE_DEFAULT_LIMIT}; bound known regions)"},
             "column": {"type": "integer", "minimum": 0, "description": "Start char on first line"}}, ["path"]),
    _schema("view_image", "Inspect a local PNG, JPEG or WebP image.",
            {"path": {"type": "string"},
             "detail": {"type": "string", "enum": ["high", "original"],
                        "description": "high (default) or original"}}, ["path"]),
    _schema("write_file", "Create or overwrite a UTF-8 file (creates parents; supports absolute, ~/ or ..).",
            {"path": _string("Relative, absolute or ~/ path"),
             "content": {"type": "string"}}, ["path", "content"]),
    _schema("edit_file", "Apply non-overlapping unique replacements atomically to a UTF-8 file.",
            {"path": {"type": "string"},
             "edits": {"type": "array", "items": EDIT_ITEM, "minItems": 1,
                       "description": "Non-overlapping edits on original text"}},
            ["path", "edits"]),
    _schema("run_command", "Run shell command (waits until exit; poll_command with job_id if running).",
            {"command": {"type": "string"}, "cwd": _string("Dir, default '.'"),
             "sudo": {"type": "boolean", "description": "Root shell after /sudo grant"},
             "timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400, "description": "Seconds (default 600; service/launch 86400)"},
             "purpose": {"type": "string", "enum": ["task", "service", "launch"], "description": "task, service (server), or launch (start-only)"},
             "background": {"type": "boolean", "description": "Start in background and return job_id immediately (only when doing parallel work)"},
             "output_mode": OUTPUT_MODE,
             "max_output_bytes": OUTPUT_BUDGET}, ["command"]),
    _schema("poll_command", "Check or wait on a job. job_id alone waits for exit; offset/output_mode reads immediately.",
            {"job_id": {"type": "string"},
             "offset": {"type": "integer", "minimum": 0, "description": "Byte offset (next_offset)"},
             "wait": {"type": "string", "enum": ["completion", "output", "immediate"],
                      "description": "completion, output (<=30s), or immediate"},
             "output_mode": OUTPUT_MODE,
             "max_output_bytes": OUTPUT_BUDGET}, ["job_id"]),
    _schema("cancel_command", "Cancel a running job and its children.",
            {"job_id": {"type": "string"}}, ["job_id"]),
]


class ToolRegistry(FileTools, SearchTools, ShellTools, WebTools, CorpusTools, VisionTools, MessagingTools):
    update_plan_enabled = False
    _tool_result_exposed = False
    parallel_safe = frozenset({"list_directory", "find_files", "search_text", "read_file", "view_image", "read_tool_result", "read_history", "read_skill"} | READ)
    def __init__(self, workspace: Path, process_manager: Any,
                 approve: Callable[[str, str], bool], redact: Callable[[str], str], permission_mode=None, *, skills=None):
        self.skills = skills
        self.workspace = Path(workspace).resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("Workspace must be a directory.")
        self.process_manager = process_manager
        self.approve = approve
        self.redact = redact
        self.permission_mode = permission_mode or (lambda: 'ask')
        self._specs = {schema["function"]["name"]: schema["function"]["parameters"] for schema in SCHEMAS}
        # Accept legacy yield_time_ms without triggering Codex's yield_time_ms=1000 prior.
        spec = self._specs["run_command"]
        self._specs["run_command"] = {**spec, "properties": {
            **spec["properties"], "yield_time_ms": {"type": "integer", "minimum": 0, "maximum": 60000}}}
        # Accept previously issued poll arguments without asking models to pick a duration.
        spec = self._specs["poll_command"]
        self._specs["poll_command"] = {**spec, "properties": {
            **spec["properties"], "wait_ms": {"type": "integer", "minimum": 0},
            "wait_for_completion": {"type": "boolean"}}}
        self.session = None
        self.changes = ChangeTracker()

    def _allowed(self, name):
        if not self.permitted(name):
            return False
        if name in ("list_sessions", "send_message"):
            return self.messaging_allowed(name)
        if name == "search_corpus":
            return True
        if name == "view_image":
            return self.vision_enabled
        if name in ("web_search", "web_fetch"):
            return self.search_enabled
        if name == "update_plan":
            return self.update_plan_enabled
        return self.permission_mode() != "read-only" or name in self.parallel_safe | {"poll_command"}

    def _update_plan(self, plan, explanation=None):
        # The paired call in the session is the snapshot. Never run or approve steps here.
        if not 1 <= len(plan) <= 12:
            raise ToolError("Provide 1 to 12 plan steps.")
        if explanation is not None and len(explanation) > 400:
            raise ToolError("Keep the plan explanation within 400 characters.")
        for index, item in enumerate(plan, 1):
            if not isinstance(item, dict) or set(item) != {"step", "status"}:
                raise ToolError(f"Plan item {index} requires exactly step and status.")
            step = item["step"]
            if not isinstance(step, str) or not step.strip() or len(step) > 160:
                raise ToolError(f"Plan step {index} must have 1 to 160 characters.")
            if item["status"] not in PLAN_STATUSES:
                raise ToolError(f"Plan item {index} needs a status from {PLAN_STATUSES}.")
        if sum(item["status"] == "in_progress" for item in plan) > 1:
            raise ToolError("Only one step can be in_progress at a time.")
        return {"ok": True, "completed": sum(item["status"] == "completed" for item in plan),
                "total": len(plan)}

    @property
    def schemas(self):
        return [item for item in SCHEMAS if self._exposed(item["function"]["name"])]

    def sudo_notice(self) -> str | None:
        grant = getattr(self.process_manager, "sudo", None)
        label = getattr(grant, "label", None)
        if isinstance(label, str) and label:
            scope = "one command" if getattr(grant, "once", False) else "this temporary session grant"
            return f"/sudo active for {scope}. Use sudo=true only when root is needed."
        return None

    def _explicitly_profiled(self, name):
        tools = (self.profile or {}).get("tools")
        return tools is not None and name in tools

    def _history_exposed(self):
        if self._explicitly_profiled("read_history"):
            return True
        data = getattr(self.session, "data", None) or {}
        return bool(data.get("summary") or data.get("context_start") or data.get("context_refs"))

    def _tool_result_needed(self):
        if self._tool_result_exposed or self._explicitly_profiled("read_tool_result"):
            return True
        data = getattr(self.session, "data", None) or {}
        if data.get("summary") or data.get("context_preview_until", 0) > data.get("context_start", 0):
            self._tool_result_exposed = True
            return True
        return False

    def expose_tool_results(self):
        self._tool_result_exposed = True

    def _exposed(self, name):
        if not self._allowed(name):
            return False
        if name == "read_skill":
            return bool(self.skill_catalog())
        if name in ("list_sessions", "send_message"):
            return self.messaging_exposed()
        if name == "read_history":
            return self._history_exposed()
        if name == "read_tool_result":
            return self._tool_result_needed()
        return True

    def _selected_skills(self):
        turn = self.session.data.get("active_turn") if self.session else None
        return [*(turn or {}).get("skills", []), *(self.profile or {}).get("skills", [])]

    def _base_skills(self):
        return list((self.profile or {}).get("skills", []))

    def skill_catalog(self):
        if not self.skills or not self._allowed("read_skill"):
            return ""
        return self.redact(self.skills.catalog(self._selected_skills()))

    def base_skill_catalog(self):
        if not self.skills or not self._allowed("read_skill"):
            return ""
        return self.redact(self.skills.catalog(self._base_skills()))

    def turn_skill_notice(self):
        if not self.skills or not self._allowed("read_skill") or not self.session:
            return ""
        turn_skills = (self.session.data.get("active_turn") or {}).get("skills") or []
        if not turn_skills:
            return ""
        rows = [{"name": key, "description": self.skills.entries[key].description, "requested": True}
                for key in turn_skills if key in self.skills.entries]
        return self.redact(json.dumps(rows, ensure_ascii=False)) if rows else ""

    def _read_skill(self, name: str, path: str = "SKILL.md", offset: int = 0):
        if not self.skills:
            raise ToolError("No Skills available.", "NOT_FOUND")
        if _protected(tuple(path.split("/"))):
            raise ToolError("Protected resource.", "PATH_DENIED")
        result = self.skills.read(self._selected_skills(), name, path, offset)
        if result["name"].startswith("workspace:"):
            libraries = getattr(self, "links", {}).get(result["name"].split(":")[1], [])
            scope = (self.profile or {}).get("corpora", libraries)
            if libraries:
                result["corpora"] = [c for c in libraries if c in scope]
        return result

    def bind_session(self, session):
        if self.session is not session:
            self.changes = ChangeTracker()
            self._collaboration_exposed = False
            self._tool_result_exposed = False
        self.session = session

    def _read_history(self, id: int, offset: int = 0, limit: int = 8000):
        if self.session is None or id > len(self.session.messages):
            raise ToolError("No archived message for this ID.", "NOT_FOUND")
        message = self.session.messages[id - 1]
        text = json.dumps({k: v for k, v in message.items() if k not in {"tool_ms", "parallel"}}, ensure_ascii=False)
        if offset > len(text):
            raise ToolError("Offset exceeds archived message.", "INVALID_OFFSET")
        end = min(len(text), offset + limit)
        return {"ok": True, "id": id, "content": text[offset:end], "next_offset": end,
                "total_chars": len(text), "truncated": end < len(text)}

    def _read_tool_result(self, tool_call_id: str, offset: int = 0, limit: int = 8000):
        if self.session is not None:
            for item in reversed(self.session.messages):
                if item.get("role") == "tool" and item.get("tool_call_id") == tool_call_id:
                    content = item["content"]
                    if offset > len(content):
                        raise ToolError("offset exceeds the archived result.", "INVALID_OFFSET")
                    end = min(len(content), offset + limit)
                    return {"ok": True, "tool_call_id": tool_call_id, "content": content[offset:end],
                            "next_offset": end, "truncated": end < len(content), "total_chars": len(content)}
        raise ToolError("No archived result for this tool_call_id.", "NOT_FOUND")

    def execute(self, name: str, arguments: dict) -> dict:
        if name not in EDIT_TOOLS:
            result = self._execute(name, arguments)
            if self.collaboration and name == "read_file":
                self.collaboration.observe(name, result, ())
            return result
        start = len(self.changes.records)
        self.changes.begin(name)
        try:
            result = self._execute(name, arguments)
        except BaseException:
            self.changes.finish({"error_code": "OUTCOME_UNKNOWN"})
            raise
        self.changes.finish(result)
        if self.collaboration:
            target = arguments.get("path") if isinstance(arguments, dict) else None
            self.collaboration.observe(name, result, self.changes.records[start:], target)
        return edit_result(name, result)

    def _execute(self, name, arguments):
        try:
            if not isinstance(name, str) or name not in self._specs:
                raise ToolError("Unknown tool name.", "UNKNOWN_TOOL")
            if not self._allowed(name):
                if name in ("list_sessions", "send_message") and not getattr(self.session, "enabled", False):
                    raise ToolError("Session messaging requires saved sessions.", "PERMISSION_DENIED")
                if name == "update_plan" or not self.permitted(name):
                    raise ToolError("Tool unavailable for this Agent or workspace.", "PERMISSION_DENIED")
                if name in ("web_search", "web_fetch"):
                    raise ToolError("Web tool disabled.", "WEB_DENIED")
                raise ToolError("This operation is unavailable in read-only mode.", "PERMISSION_DENIED")
            arguments = normalize_arguments(name, arguments, self._specs[name])
            self._validate(name, arguments)
            self._check_cancelled()
            result = getattr(self, "_" + name)(**arguments)
            return self._redact(result)
        except (ToolError, OSError, ValueError, TypeError) as exc:
            code = exc.code if isinstance(exc, ToolError) else (
                "FILE_EXISTS" if isinstance(exc, FileExistsError) else
                "NOT_FOUND" if isinstance(exc, FileNotFoundError) else
                "IO_ERROR" if isinstance(exc, OSError) else "INVALID_ARGUMENT")
            return tool_failure(code, _bounded_text(self.redact(str(exc)), 2000))

    def _check_cancelled(self) -> None:
        event = getattr(self.process_manager, "cancel_event", None)
        if event is not None and event.is_set():
            raise KeyboardInterrupt()

    def _approve_file(self, detail: str) -> bool:
        try:
            approved = self.approve("file", self.redact(detail))
        except Exception as exc:
            raise ToolError(f"File approval failed: {exc}", "APPROVAL_FAILED") from exc
        self._check_cancelled()
        return approved

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {key: self._redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        return value

    def _validate(self, name: str, args: dict) -> None:
        if not isinstance(args, dict):
            raise ToolError("Tool arguments must be an object.")
        spec = self._specs[name]
        if set(args) - set(spec["properties"]):
            raise ToolError("Unknown arguments: " + ", ".join(str(k) for k in set(args) - set(spec["properties"])))
        for key in spec["required"]:
            if key not in args:
                raise ToolError(f"Missing required argument: {key}")
        for key, value in args.items():
            rule = spec["properties"][key]
            kind = rule["type"]
            valid = ((kind == "string" and isinstance(value, str))
                     or (kind == "integer" and type(value) is int)
                     or (kind == "number" and type(value) in (int, float))
                     or (kind == "boolean" and type(value) is bool)
                     or (kind == "array" and isinstance(value, list))
                     or (kind == "object" and isinstance(value, dict)))
            if not valid:
                raise ToolError(f"{key} must be {kind}.")
            if "enum" in rule and value not in rule["enum"]:
                raise ToolError(f"{key} must be one of {rule['enum']}.")
            _validate_bounds(key, value, rule)
            if isinstance(value, str) and len(value) > MAX_FILE_BYTES:
                raise ToolError(f"{key} exceeds the {MAX_FILE_BYTES}-character limit.")
