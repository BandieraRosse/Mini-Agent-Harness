"""Read explicitly selected, sanitized checkpoint JSON. Never run commands or print trace text."""
import argparse
from collections import Counter
import json
from pathlib import Path

EDITS = {"write_file", "edit_file", "apply_patch", "repair_patch", "replace_text", "create_file"}
PROTOCOL = {"INVALID_ARGUMENT", "PATCH_ID_INVALID", "PATCH_NOT_PENDING", "PATCH_EXPIRED"}


def obj(text):
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def observations(messages):
    pending = {}
    for message in messages:
        role = message["role"]
        if role == "user" and not (message.get("content") or "").startswith("MiniAgent runtime:"):
            yield None
        for call in message.get("tool_calls", []):
            pending[call["id"]] = call["function"]
        if role == "tool":
            function = pending.pop(message["tool_call_id"])
            yield function["name"], obj(function.get("arguments")), obj(message.get("content"))
    if pending:
        raise ValueError("Incomplete call group")


def count_session(data, counts):
    previous = None
    shell_seen = False
    for event in observations(data["messages"]):
        if event is None:
            previous = None
            continue
        name, args, result = event
        counts["calls"] += 1
        if name not in EDITS:
            if previous and name == "run_command" and not shell_seen:
                counts["shell_candidates"] += 1
                shell_seen = True
            if previous in PROTOCOL | {"PATCH_SYNTAX_ERROR"} and name == "read_file":
                counts["reread_candidates"] += 1
            continue
        shell_seen = False
        counts["edits"] += 1
        if previous and isinstance(args.get("patch"), str):
            counts["retry_patch_chars"] += len(args["patch"])
        if result.get("ok") is True:
            counts["successes"] += 1
            counts["recoveries" if previous else "first_successes"] += 1
            previous = None
            continue
        error = result.get("error_code") or "UNKNOWN"
        counts["failure_sequences"] += int(previous is None)
        counts["repeated_failures"] += int(previous == error)
        counts["protocol_errors"] += int(error in PROTOCOL)
        counts["syntax_errors"] += int(error == "PATCH_SYNTAX_ERROR")
        counts["mismatches"] += int(error in {"EDIT_CONFLICT", "PATCH_CONTEXT_MISMATCH"})
        counts["partial_writes"] += int(error == "PARTIAL_WRITE")
        previous = error
    for key in ("prompt", "completion"):
        value = data.get("usage", {}).get(key)
        if type(value) is int:
            counts[key + "_tokens"] += value


def analyze(sessions):
    counts = Counter(dict.fromkeys(("calls", "edits", "successes", "first_successes", "failure_sequences",
                                   "recoveries", "repeated_failures", "protocol_errors", "syntax_errors",
                                   "mismatches", "partial_writes", "shell_candidates", "reread_candidates",
                                   "retry_patch_chars"), 0))
    for session in sessions:
        count_session(session, counts)

    def ratio(key, total):
        return counts[key] / total if total else None

    starts = counts["first_successes"] + counts["failure_sequences"]
    failed = counts["edits"] - counts["successes"]
    return {**counts, "first_success_rate": ratio("first_successes", starts),
            "recovery_rate": ratio("recoveries", counts["failure_sequences"]),
            "shell_candidate_rate": ratio("shell_candidates", failed),
            "edit_calls_per_success": ratio("edits", counts["successes"]),
            **{key + "_rate": ratio(key, counts["edits"]) for key in (
                "protocol_errors", "syntax_errors", "mismatches", "repeated_failures")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    paths = parser.parse_args().files
    try:
        report = analyze(json.loads(path.read_text(encoding="utf-8")) for path in paths)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        parser.error("Expected sanitized session JSON with complete tool pairs.")
    print(json.dumps(report, indent=2))
