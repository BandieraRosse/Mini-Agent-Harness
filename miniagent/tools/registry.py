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


def normalize_arguments(name, arguments, spec):
    """Accept provider placeholders without changing the archived call."""
    if not isinstance(arguments, dict):
        raise ToolError("Tool arguments must be an object.")
    result = arguments.copy()
    for key in spec["properties"].keys() - set(spec["required"]):
        value = arguments.get(key)
        if value is None:
            result.pop(key, None)
    if name == "edit_file":
        if "edits" not in result and "old_text" in result and "new_text" in result:
            result["edits"] = [{"old_text": result.pop("old_text"), "new_text": result.pop("new_text")}]
        elif isinstance(result.get("edits"), str):
            try:
                parsed = json.loads(result["edits"])
            except ValueError as exc:
                raise ToolError("edits must be a JSON array of {old_text, new_text} objects.") from exc
            result["edits"] = parsed
    if name == "poll_command" and type(result.get("wait_for_completion")) is bool:
        result.setdefault("wait", "completion" if result.pop("wait_for_completion") else "output")
    if name == "run_command" and type(result.get("yield_time_ms")) is int:
        result["yield_time_ms"] = min(result["yield_time_ms"], 60_000)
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
               "description": "page + offset reads retained logs."}
OUTPUT_BUDGET = {"type": "integer", "minimum": 256, "maximum": 65536,
                 "description": "Default bytes: running 2048, ok 16384, fail 24576."}
EDIT_ITEM = {"type": "object", "additionalProperties": False, "required": ["old_text", "new_text"],
             "properties": {"old_text": _string("Nonempty unique text to replace"),
                            "new_text": _string("Replacement text")}}


PLAN_STATUSES = ["pending", "in_progress", "completed"]
PLAN_ITEM = {"type": "object", "additionalProperties": False, "required": ["step", "status"],
             "properties": {"step": {"type": "string", "minLength": 1, "maxLength": 160},
                            "status": {"type": "string", "enum": PLAN_STATUSES}}}
SCHEMAS = [
    _schema("list_sessions", "Other active sessions in this workspace and their recent edits.", {}, []),
    _schema("send_message", "Queue a peer note (no secrets; queued does not mean read).",
            {"target": _string("Session ID or unique prefix"),
             "message": {"type": "string", "minLength": 1, "maxLength": 2000}}, ["target", "message"]),
    _schema("update_plan", "Show the current plan (at most one step in_progress). Skip routine tasks.",
            {"plan": {"type": "array", "items": PLAN_ITEM, "minItems": 1, "maxItems": 12},
             "explanation": {**_string("Short reason for plan change"), "maxLength": 400}}, ["plan"]),
    *CORPUS_SCHEMAS,
    _schema("web_search", "Search public web sources (short public queries only; no secrets or private code).",
            {"query": _string("Focused query (<=512 chars); prefer domains over site:"),
             "category": {"type": "string", "enum": ["auto", "news"],
                          "description": "news downranks generic pages; verify dates via web_fetch"},
             "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
             "domains": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10}},
            ["query"]),
    _schema("web_fetch", "Fetch public HTTP(S) text (standard ports, no credentials). Page with next_offset.",
            {"url": _string("Public HTTP(S) URL"),
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 24000}}, ["url"]),
    _schema("read_skill", "Read a catalog Skill's SKILL.md or resource file. Page with next_offset.",
            {"name": _string("Scoped skill name from catalog"),
             "path": _string("SKILL.md (default) or relative resource path"),
             "offset": {"type": "integer", "minimum": 0}}, ["name"]),
    _schema("read_history", "Read an archived session message as JSON by 1-based history ID.",
            {"id": {"type": "integer", "minimum": 1},
             "offset": {"type": "integer", "minimum": 0, "description": "Char offset, default 0"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 24000}}, ["id"]),
    _schema("read_tool_result", "Page through an archived tool result by result_ref.",
            {"tool_call_id": _string("Original call ID / result_ref"),
             "offset": {"type": "integer", "minimum": 0, "description": "Char offset, default 0"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 24000}}, ["tool_call_id"]),
    _schema("list_directory", "List workspace directory entries (excludes secrets and generated dirs).",
            {"path": _string("Relative dir, default '.'"),
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []),
    _schema("find_files", "Find workspace files by glob (excludes binaries, secrets and generated dirs).",
            {"pattern": _string("Glob ('**' spans dirs; slash-free matches basename; default '*')"),
             "path": _string("Search dir, default '.'"),
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []),
    _schema("search_text", "Search workspace text (case-sensitive by default). Pass query or queries (not both); regex uses query only.",
            {"regex": {"type": "boolean", "description": "Python re per line (1-1024 chars); default false"},
             "query": _string("Nonempty literal or regex"), "path": _string("File or dir, default '.'"),
             "queries": {"type": "array", "items": {"type": "string", "maxLength": 4096},
                         "minItems": 1, "maxItems": 16, "description": "Literal single-line terms matched in one scan"},
             "case_sensitive": {"type": "boolean"},
             "include_glob": _string("Include path glob, default '*'"),
             "exclude_glob": _string("Exclude path glob"),
             "context_lines": {"type": "integer", "minimum": 0, "maximum": 5},
             "files_only": {"type": "boolean", "description": "Unique file paths only; offset counts files"},
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, []),
    _schema("read_file", "Read line-numbered UTF-8 text (including .miniagent/logs/compact.log). Page via next_offset/next_column.",
            {"path": _string("Workspace-relative file"),
             "offset": {"type": "integer", "minimum": 1, "description": "Start line, default 1"},
             "limit": {"type": "integer", "minimum": 1, "maximum": READ_FILE_MAX_LIMIT,
                       "description": f"Max lines, default {READ_FILE_DEFAULT_LIMIT} (use smaller limit for known regions)"},
             "column": {"type": "integer", "minimum": 0, "description": "Start char on first line, default 0"}}, ["path"]),
    _schema("view_image", "Inspect a local PNG, JPEG or WebP image.",
            {"path": _string("Workspace-relative image"),
             "detail": {"type": "string", "enum": ["high", "original"],
                        "description": "high (default) or original for fine detail"}}, ["path"]),
    _schema("list_symbols", "List Python/C/C++/GLSL symbols and line ranges.",
            {"path": _string("Python, C/C++, .h/.inc or GLSL file"),
             "offset": {"type": "integer", "minimum": 0},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, ["path"]),
    _schema("write_file", "Create or overwrite a UTF-8 file (creates parents; supports absolute, ~/ or ..).",
            {"path": _string("Target path (workspace-relative, absolute or ~/)"),
             "content": _string("Full file content")}, ["path", "content"]),
    _schema("edit_file", "Apply one or more non-overlapping unique replacements atomically to an existing UTF-8 file.",
            {"path": _string("Workspace-relative file"),
             "edits": {"type": "array", "items": EDIT_ITEM, "minItems": 1,
                       "description": "Non-overlapping {old_text, new_text} edits on original text"}},
            ["path", "edits"]),
    _schema("run_command", "Run a shell command (waits until exit by default; use poll_command with job_id if incomplete).",
            {"command": _string("Shell command"), "cwd": _string("Working dir, default '.'"),
             "sudo": {"type": "boolean", "description": "Linux root shell after /sudo grant only; never embed sudo"},
             "timeout": {"type": "number", "exclusiveMinimum": 0, "maximum": 86400, "description": "Lifetime in seconds (default: task 600, service/launch 86400)"},
             "purpose": {"type": "string", "enum": ["task", "service", "launch"], "description": "task (wait), service (server), or launch (start-only); stops on exit"},
             "yield_time_ms": {"type": "integer", "minimum": 0, "maximum": 60000, "description": "Return early after ms (0 immediate; service/launch default immediate)"},
             "output_mode": OUTPUT_MODE,
             "max_output_bytes": OUTPUT_BUDGET}, ["command"]),
    _schema("poll_command", "Check or wait on a command job. job_id alone waits for exit; offset or output_mode reads immediately.",
            {"job_id": _string("Job ID from run_command"),
             "offset": {"type": "integer", "minimum": 0, "description": "Byte offset (use next_offset or output_tail_end_offset)"},
             "wait": {"type": "string", "enum": ["completion", "output", "immediate"],
                      "description": "completion (until exit or timeout), output (unread or exit up to 30s), immediate"},
             "output_mode": OUTPUT_MODE,
             "max_output_bytes": OUTPUT_BUDGET}, ["job_id"]),
    _schema("cancel_command", "Cancel a running job and its children.",
            {"job_id": _string("Job ID from run_command")}, ["job_id"]),
]


class ToolRegistry(FileTools, SearchTools, ShellTools, WebTools, CorpusTools, VisionTools, MessagingTools):
    update_plan_enabled = False
    _tool_result_exposed = False
    parallel_safe = frozenset({"list_directory", "find_files", "search_text", "read_file", "view_image", "list_symbols", "read_tool_result", "read_history", "read_skill"} | READ)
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
        spec = self._specs["run_command"]
        self._specs["run_command"] = {**spec, "properties": {
            **spec["properties"], "background": {"type": "boolean"}}}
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
            if self.collaboration and name in ("read_file", "list_symbols"):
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
