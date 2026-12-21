"""One bounded, short-lived failed context patch per live tool session."""
from dataclasses import dataclass
import secrets
import time

from ..tool_errors import ToolError, tool_failure


@dataclass
class PendingPatch:
    id: str
    expires: float
    sections: dict
    fingerprints: dict
    failures: list

    def validate_id(self, patch_id):
        if time.monotonic() >= self.expires:
            raise ToolError("Repair ID expired.", "PATCH_EXPIRED")
        if self.id != patch_id:
            raise ToolError("Unknown repair ID.", "PATCH_ID_INVALID")

    def repair(self, replacements):
        required = {}
        for error in self.failures:
            required.setdefault(error["path"], []).append(error["hunk"] - 1)
        if {p: len(v) for p, v in required.items()} != {p: len(v) for p, v in replacements.items()}:
            raise ToolError("Supply only all failed hunks in original order for each affected file.")
        sections = {path: hunks.copy() for path, hunks in self.sections.items()}
        for path, indices in required.items():
            for i, hunk in zip(indices, replacements[path]):
                sections[path][i] = hunk
        return sections


def cacheable(sections):
    size = count = 0
    for path, hunks in sections.items():
        size += len(path)
        for hunk in hunks:
            count += len(hunk.body) + 1
            size += len(hunk.anchor) + sum(len(t) for _, t, _ in hunk.body)
    return size <= 512_000 and count <= 12_000


def mismatch(sections, fingerprints, failures, missed, redact, attempt):
    for item in failures:
        for field in ("expected", "actual"):
            if field in item:
                item[field] = redact(item[field])[:200]
    total = sum(map(len, sections.values()))
    first = failures[0]
    message = (f"{first['path'][:120]} hunk {first['hunk']}: {first['reason']}. "
               f"{missed}/{total} failed. No files modified.")
    code = ("PATCH_CONTEXT_MISMATCH", "PATCH_REREAD_REQUIRED", "PATCH_RETRY_LIMIT")[attempt - 1]
    result = tool_failure(code, message, files_modified=False,
                          failed_hunks=failures, failed_count=missed, total_hunks=total,
                          diagnostics_truncated=missed > len(failures))
    pending = None
    if attempt == 1 and missed == len(failures) and cacheable(sections):
        pending = PendingPatch(secrets.token_hex(8), time.monotonic() + 600, sections, fingerprints, failures)
        result.update(patch_id=pending.id, next_action=(
            "Nearby text is a hint, not a match. Check every failed hunk. "
            "Use repair_patch with patch_id and a context patch containing only the corrected failed hunks "
            "in original order per file. All files will be rechecked."))
    if any(e["reason"] == "no_match" and e.get("expected", "").strip() in
           ("*** End Patch", "*** End of File") for e in failures):
        result["next_action"] += " An indented end marker counts as existing text; control markers start in column one."
    return pending, result
