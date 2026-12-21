"""Stable tool failures shared by dispatch, file operations, and processes."""


NEXT_ACTIONS = {
    "PATCH_EMPTY_FILE": "Check the path. For an intended empty file use replace_text with initialize_empty=true and empty old_text; otherwise report the blocker.",
    "PATCH_REREAD_REQUIRED": "Repeated mismatch. Reread the affected region and rebuild the full patch.",
    "PATCH_RETRY_LIMIT": "Stop this patch chain. Report the repeated mismatch and ask to confirm the target or intended change.",
    "WEB_DENIED": "Respect web restrictions. Do not bypass them with another tool.",
    "WEB_ERROR": "Check the source, service status or search configuration.",
    "PERMISSION_DENIED": "Respect read-only mode; ask the user to change permissions if the task requires writes or commands.",
    "INVALID_ARGUMENT": "Correct the arguments before calling again.",
    "INVALID_REGEX": "Correct the Python regular expression before retrying.",
    "REGEX_TIMEOUT": "Simplify the expression or narrow the search path before retrying.",
    "REGEX_WORKER_FAILED": "Use literal search or check the local Python installation.",
    "UNKNOWN_TOOL": "Use a tool from the advertised tool list.",
    "PATH_DENIED": "Use an allowed workspace path; do not bypass the restriction.",
    "NOT_FOUND": "Inspect the workspace and correct the path.",
    "FILE_EXISTS": "Read the existing file before deciding how to edit it.",
    "UNSUPPORTED_FILE": "Select a supported UTF-8 text file.",
    "EDIT_CONFLICT": "Read the affected file again before preparing a new edit.",
    "PATCH_NOT_PENDING": "No live repair. Send the full intended patch without an ID, never a partial replacement.",
    "PATCH_ID_INVALID": "Rebuild the full patch without a repair ID.",
    "PATCH_EXPIRED": "Check the affected files and rebuild the full patch.",
    "PATCH_CONTEXT_MISMATCH": "Inspect failed hunks, read missing context as needed and rebuild the full patch.",
    "PATCH_SYNTAX_ERROR": "Fix the indicated patch line and resubmit the complete patch.",
    "APPROVAL_DENIED": "Respect the denial; do not retry through another tool.",
    "APPROVAL_FAILED": "Resolve the approval failure before requesting the action again.",
    "COMMAND_DENIED": "Respect the command restriction; do not bypass it.",
    "JOB_LIMIT": "Wait for or cancel an existing job before starting another.",
    "UNKNOWN_JOB": "Inspect actual state; do not replay the command automatically.",
    "INVALID_OFFSET": "Use a returned next_offset or tail_start_offset.",
    "COMMAND_TIMEOUT": "Inspect output and side effects before deciding whether to run again.",
    "COMMAND_CANCELLED": "Respect the cancellation and inspect any partial effects.",
    "COMMAND_FAILED": "Inspect the exit code and output before correcting the command or project.",
    "EXECUTION_FAILED": "Inspect actual state before deciding whether to run again.",
    "OUTPUT_CAPTURE_FAILED": "Output may be incomplete; inspect actual state before acting.",
    "PARTIAL_WRITE": "Read all affected files before retrying; some changes were already applied.",
    "IO_ERROR": "Inspect filesystem state and permissions before trying again.",
    "OUTCOME_UNKNOWN": "Inspect actual state; do not replay automatically.",
}


def tool_failure(code: str, message: str, **extra) -> dict:
    # No current failure promises that replaying the same action is safe.
    return {"ok": False, "error_code": code, "error": message,
            "retryable": False, "next_action": NEXT_ACTIONS[code], **extra}


class ToolError(ValueError):
    def __init__(self, message: str, code: str = "INVALID_ARGUMENT"):
        super().__init__(message)
        self.code = code
