"""Export compact per-instance data and reproduce paired SWE-bench comparisons offline."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
from statistics import mean, median


OUTCOMES = ("resolved", "unresolved", "empty_patch", "error")
FIELDS = ("prompt", "cached", "completion", "reasoning", "requests", "patch_bytes",
          "first_edit_tool", "first_test_command")
LABEL = re.compile(r"[A-Za-z0-9_.-]{1,100}")
INSTANCE = re.compile(r"[A-Za-z0-9_.-]+__[-\w]+-\d+")


def _label(name):
    if not isinstance(name, str) or not LABEL.fullmatch(name) or name in (".", ".."):
        raise ValueError("Invalid run label")
    return name


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _counts(record):
    counts = {}
    for field in FIELDS:
        value = record.get(field)
        if value is None and field in ("requests", "patch_bytes"):
            raise ValueError(f"Missing {field}")
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"Invalid {field}")
        counts[field] = value
    if "compactions" in record or "fallbacks" in record:
        total, failed = record.get("compactions"), record.get("fallbacks")
        if type(total) is not int or type(failed) is not int or not 0 <= failed <= total:
            raise ValueError("Invalid compaction counters")
        counts.update(compactions=total, fallbacks=failed)
    if type(record["seconds"]) not in (float, int) or not 0 <= record["seconds"] < 1e7:
        raise ValueError("Invalid duration")
    counts["seconds"] = record["seconds"]
    for field in ("calls", "errors", "truncated"):
        items = record[field]
        for name, count in items.items():
            if not re.fullmatch("[a-z_]{1,40}(/[A-Z_]{1,40}|/other)?", name) or type(count) is not int or count < 0:
                raise ValueError(f"Invalid {field} counter")
        counts[field] = dict(sorted(items.items()))
    return counts


def controls(paths):
    """Use only completed reference verdicts. Gold can list 500 submitted IDs for a subset."""
    results = {}
    for path in paths:
        report = _read(path / "gold.control.json")
        passed = set(report["resolved_ids"])
        failed = set(report["unresolved_ids"])
        if (passed & failed or passed | failed != set(report["completed_ids"])
                or len(passed | failed) != report["total_instances"] or report["error_ids"]):
            raise ValueError("Incomplete or inconsistent reference control")
        for iid in passed | failed:
            if iid in results or not INSTANCE.fullmatch(iid):
                raise ValueError("Duplicate or invalid reference control")
            results[iid] = iid in passed
    return results


def passing_controls(data):
    if any(type(r.get("control_passed")) is not bool for r in data["cases"].values()):
        raise ValueError("Missing reference verdicts")
    subset = {k: v for k, v in data["cases"].items() if v["control_passed"]}
    if not subset:
        raise ValueError("No passing reference controls")
    return dict(data, cases=subset)


def _test_counts(path, iid, outcome):
    """Only count graded tests. A missing report does not mean zero failures."""
    detail = path / "logs" / "run_evaluation" / "verified" / "miniagent" / iid / "report.json"
    if outcome not in ("resolved", "unresolved") or not detail.is_file():
        return {}
    row = _read(detail)[iid]
    if row.get("resolved") is not (outcome == "resolved"):
        raise ValueError(f"Conflicting test report for {iid}")
    if not row.get("tests_status"):
        return {}
    counts = {}
    for group in ("FAIL_TO_PASS", "PASS_TO_PASS"):
        status = row["tests_status"][group]
        for kind in ("success", "failure"):
            if not isinstance(status.get(kind), list):
                raise ValueError(f"Malformed test report for {iid}")
            counts[f"{group.lower()}_{kind}"] = len(status[kind])
    return {"tests": counts}


def collect(path, control=None):
    """Read only manifests, counters and official verdicts. Never read patches or traces."""
    manifest = _read(path / "manifest.json")
    report = _read(path / "miniagent.verified.json")
    ids = manifest["instances"]
    if (len(ids) != len(set(ids)) or len(ids) != report["submitted_instances"] or not ids
            or set(ids) != set(report["submitted_ids"])):
        raise ValueError("Expected one submission per selected instance")
    data = {name: _label(manifest[name]) for name in ("commit", "model", "effort", "api", "prompt_sha256")}
    for name in ("steps", "max_tokens", "timeout"):
        if type(manifest[name]) is not int or manifest[name] <= 0:
            raise ValueError(f"Invalid {name}")
        data[name] = manifest[name]
    data["goal"] = manifest.get("goal") is True
    data["harness"] = _label(manifest.get("harness", "miniagent"))
    if "context_tokens" in manifest:
        window = manifest["context_tokens"]
        if type(window) is not int or window <= data["max_tokens"] + 4096:
            raise ValueError("Invalid context_tokens")
        data["context_tokens"] = window
    if "resume_after" in manifest:
        step = manifest["resume_after"]
        if (not data["goal"] or type(step) is not int or not 0 < step < data["steps"]
                or manifest.get("check") != "git diff --check"):
            raise ValueError("Invalid restart configuration")
        data.update(resume_after=step, check="git diff --check")
    data["run"] = _label(path.name)
    cases = data["cases"] = {}
    for iid in ids:
        if not INSTANCE.fullmatch(iid):
            raise ValueError("Invalid instance identifier")
        row = _read(path / f"{iid}.json")
        outcomes = [key for key in OUTCOMES if iid in report[key + "_ids"]]
        if len(outcomes) != 1 or row["instance_id"] != iid:
            raise ValueError(f"Ambiguous or missing verdict for {iid}")
        if (outcomes[0] == "empty_patch") != (row["patch_bytes"] == 0):
            raise ValueError(f"Empty patch mismatch for {iid}")
        cases[iid] = dict(stop=_label(row["stop"]), outcome=outcomes[0], **_counts(row))
        cases[iid].update(_test_counts(path, iid, outcomes[0]))
        if control is not None:
            if iid not in control:
                raise ValueError(f"Missing reference verdict for {iid}")
            cases[iid]["control_passed"] = control[iid]
        if "resume_after" in data:
            for field in ("restarted", "check_passed"):
                if type(row[field]) is not bool:
                    raise ValueError("Invalid restart counters")
                cases[iid][field] = row[field]
    return data


def aggregate(data):
    rows = list(data["cases"].values())
    outcomes = Counter(r["outcome"] for r in rows)
    totals = {}
    for key in ("prompt", "cached", "completion", "reasoning"):
        values = [r[key] for r in rows]
        totals[key] = None if None in values else sum(values)
    if totals["cached"] is not None and totals["prompt"]:
        totals["cache_rate"] = totals["cached"] / totals["prompt"]
        totals["uncached"] = totals["prompt"] - totals["cached"]
    if "resume_after" in data:
        totals.update(restarted=sum(r["restarted"] for r in rows),
                      check_passed=sum(r["check_passed"] for r in rows))
    if all("control_passed" in r for r in rows):
        totals["control_passed"] = sum(r["control_passed"] for r in rows)
    if all("compactions" in r for r in rows):
        totals.update(compactions=sum(r["compactions"] for r in rows),
                      fallbacks=sum(r["fallbacks"] for r in rows),
                      compacted_cases=sum(r["compactions"] > 0 for r in rows))
    tests = [r["tests"] for r in rows if "tests" in r]
    if tests:
        totals.update(test_reports=len(tests),
                      cases_with_failed_targets=sum(t["fail_to_pass_failure"] > 0 for t in tests),
                      cases_with_failed_regressions=sum(t["pass_to_pass_failure"] > 0 for t in tests))
    return {**{name: outcomes[name] for name in OUTCOMES}, **totals, "n": len(rows),
            "mean_tools": mean(sum(r["calls"].values()) for r in rows),
            "mean_requests": mean(r["requests"] for r in rows),
            "median_seconds": median(r["seconds"] for r in rows),
            "mean_seconds": mean(r["seconds"] for r in rows),
            "timeouts": sum(r["stop"] == "timeout" for r in rows)}


def paired(before, after):
    if before.get("context_tokens") != after.get("context_tokens"):
        raise ValueError("Cannot pair different context_tokens settings")
    for key in ("model", "effort", "api", "prompt_sha256", "steps", "max_tokens", "timeout"):
        if before[key] != after[key]:
            raise ValueError(f"Cannot pair different {key} settings")
    left, right = before["cases"], after["cases"]
    if left.keys() != right.keys():
        raise ValueError("Expected identical instance sets")
    wins, losses = [], []
    for iid in left:
        a, b = left[iid]["outcome"], right[iid]["outcome"]
        if "error" in (a, b):
            raise ValueError(f"Resolve evaluator errors before pairing {iid}")
        if (a == "resolved") != (b == "resolved"):
            (wins if b == "resolved" else losses).append(iid)
    return {"wins": wins, "losses": losses, "ties": len(left) - len(wins) - len(losses)}


def group(runs, selection):
    """Join disjoint batches of the same experiment without mixing revisions or budgets."""
    def settings(run):
        return {k: v for k, v in run.items() if k not in ("run", "cases")}

    names = selection.split(",")
    config = settings(runs[names[0]])
    cases = {}
    for name in names:
        run = runs[name]
        if settings(run) != config:
            raise ValueError("Only identical experiment settings can be joined")
        if cases.keys() & run["cases"].keys():
            raise ValueError("Cannot join repeated instances")
        cases.update(run["cases"])
    return {**config, "run": selection, "cases": cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="+", type=Path, help="run directories or exported JSONL files")
    parser.add_argument("--export", type=Path, help="write one sanitized JSON line per run")
    parser.add_argument("--pair", nargs=2, metavar=("BEFORE", "AFTER"),
                        help="compare runs, joining disjoint batches on either side with commas")
    parser.add_argument("--gold", type=Path, action="append", help="one official reference run directory (repeatable)")
    parser.add_argument("--passing-controls-only", action="store_true", help="also require a passing official control")
    args = parser.parse_args()
    if (args.gold or args.export) and not all(p.is_dir() for p in args.sources):
        parser.error("only run directories can be exported or annotated with new controls")
    if args.export and args.passing_controls_only:
        parser.error("exports must include every selected instance")
    control = controls(args.gold) if args.gold else None
    runs = {}
    for path in args.sources:
        records = [collect(path, control)] if path.is_dir() else map(json.loads, path.read_text(encoding="utf-8").splitlines())
        for record in records:
            if args.passing_controls_only:
                record = passing_controls(record)
            name = record["run"]
            if name in runs:
                parser.error("duplicate run name")
            runs[name] = record
            print(name, json.dumps(aggregate(record), sort_keys=True))
    if args.pair:
        left, right = (group(runs, selection) for selection in args.pair)
        for dataset in (left, right):
            if "," in dataset["run"]:
                print(dataset["run"], json.dumps(aggregate(dataset), sort_keys=True))
        print("paired", json.dumps(paired(left, right)))
    if args.export:
        text = "".join(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in runs.values())
        args.export.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
