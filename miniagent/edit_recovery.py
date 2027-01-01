"""Describe safe next steps without replaying a write."""
from dataclasses import dataclass

from .budget import EDIT_TOOLS

ACTIONS = {
    "EDIT_CONFLICT": ("reread_changed_files", True),
    "PARTIAL_WRITE": ("inspect_applied_files", True),
    "IO_ERROR": ("inspect_files", True),
    "INVALID_ARGUMENT": ("correct_arguments", False),
    "NOT_FOUND": ("inspect_files", False),
    "UNSUPPORTED_FILE": ("inspect_files", False),
    "APPROVAL_DENIED": ("stop_write", False),
    "APPROVAL_FAILED": ("stop_write", False),
    "PERMISSION_DENIED": ("stop_write", False),
    "PATH_DENIED": ("stop_write", False),
}


def edit_result(name, result, can_repair=False):
    del can_repair
    code = result.get("error_code")
    if code not in ACTIONS:
        return result
    action, reread = ACTIONS[code]
    if code == 'EDIT_CONFLICT':
        reason = result.setdefault('reason', 'file_changed')
        if reason == 'preflight_expired':
            action, reread = 'resubmit_full_batch', True
            result['next_action'] = 'Reread and submit the full batch without reuse. No file change was inferred.'
        elif reason == 'overlap':
            action, reread = 'merge_overlapping_edits', False
            result['next_action'] = 'Combine overlapping changes against the same original text.'
        elif reason == 'empty':
            action, reread = 'initialize_empty_file', False
            result['next_action'] = 'Use write_file to initialize this empty file.'
        elif result.get('context_complete'):
            action, reread = 'correct_anchors', False
    recovery = {"action": action}
    if action == "correct_arguments":
        recovery["tool"] = name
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
        if self.failures >= 2 and "recovery" in result:
            recovery = result["recovery"]
            recovery.update(consecutive_failures=self.failures, repeated_error=self.last_error == code)
            if self.no_writes:
                recovery["hint"] = "These edit attempts wrote no files. Follow the recovery action."
        self.last_error = code
