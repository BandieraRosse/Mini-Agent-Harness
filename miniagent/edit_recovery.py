"""Describe safe next steps without replaying a write."""
from dataclasses import dataclass

from .budget import EDIT_TOOLS
from .tool_errors import NEXT_ACTIONS

ACTIONS = {
    "PATCH_EMPTY_FILE": ("verify_empty_target", False),
    "PATCH_REREAD_REQUIRED": ("rebuild_full", True),
    "PATCH_RETRY_LIMIT": ("stop_write", False),
    "PATCH_SYNTAX_ERROR": ("resubmit_full", False),
    "PATCH_CONTEXT_MISMATCH": ("rebuild_full", None),
    "PATCH_NOT_PENDING": ("resubmit_without_id", False),
    "PATCH_ID_INVALID": ("rebuild_full", None),
    "PATCH_EXPIRED": ("rebuild_full", True),
    "EDIT_CONFLICT": ("reread_changed_files", True),
    "PARTIAL_WRITE": ("inspect_applied_files", True),
    "IO_ERROR": ("inspect_files", True),
    "INVALID_ARGUMENT": ("correct_arguments", False),
    "APPROVAL_DENIED": ("stop_write", False),
    "APPROVAL_FAILED": ("stop_write", False),
    "PERMISSION_DENIED": ("stop_write", False),
    "PATH_DENIED": ("stop_write", False),
}


def edit_result(name, result, can_repair):
    code = result.get("error_code")
    if code not in ACTIONS:
        return result
    if not can_repair and result.pop("patch_id", None):
        result["next_action"] = NEXT_ACTIONS[code]
    action, reread = ACTIONS[code]
    recovery = {"action": action}
    if result.get("patch_id"):
        recovery.update(action="repair_failed_hunks", tool="repair_patch")
    elif action in ("resubmit_full", "rebuild_full", "resubmit_without_id"):
        recovery["tool"] = "apply_patch"
    elif action == "correct_arguments":
        recovery["tool"] = name
    if code == "PATCH_SYNTAX_ERROR":
        recovery["preserve_intent"] = True
    if reread is not None:
        recovery["requires_reread"] = reread
    if code != "IO_ERROR":
        result.setdefault("files_modified", code == "PARTIAL_WRITE")
    result["recovery"] = recovery
    return result


@dataclass
class EditRecovery:
    failures: int = 0
    last_error: str | None = None
    no_writes: bool = True

    def observe(self, name, result):
        if name not in EDIT_TOOLS:
            return
        if result.get("ok"):
            self.failures, self.last_error, self.no_writes = 0, None, True
            return
        self.failures += 1
        self.no_writes &= result.get("files_modified") is False
        code = result.get("error_code")
        if code in ("PATCH_REREAD_REQUIRED", "PATCH_RETRY_LIMIT"):
            code = "PATCH_CONTEXT_MISMATCH"
        if self.failures >= 2 and "recovery" in result:
            recovery = result["recovery"]
            recovery.update(consecutive_failures=self.failures, repeated_error=self.last_error == code)
            if self.no_writes:
                recovery["hint"] = "These edit attempts wrote no files. Follow the recovery action."
        self.last_error = code
