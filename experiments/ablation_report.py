"""Summarize matched A–G runs. No endpoint, patch, prompt, tool content or error text in the export."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re


def _traffic(meter, trace):
    # Retries are counted separately, not as decisions or as zero-cost completions.
    usage = [m for m in meter if m.get("http") == 200]
    if len(usage) != len(trace) or not trace:
        raise ValueError("Cannot align usage and observations")
    for m, row in zip(usage, trace):
        if Counter(t["name"] for t in row["tools"]) != m["calls"]:
            raise ValueError("Mismatched tool calls")
        if not all(type(m.get(k)) is int and m[k] >= 0 for k in ("input", "cached", "output")):
            raise ValueError("Unknown usage in completed request")
        if m["cached"] > m["input"]:
            raise ValueError("Invalid cache count")
    gaps = [max(0, a["input"] - b["cached"]) for a, b in zip(usage, usage[1:])]
    return dict(rounds=len(trace), retries=len(meter) - len(trace),
                input=sum(m["input"] for m in usage), uncached=sum(m["input"] - m["cached"] for m in usage),
                output=sum(m["output"] for m in usage), breaks=sum(r["removed"] > 0 for r in trace),
                gap=sum(gaps), large_gaps=sum(g > 128 for g in gaps),
                broken_gap=sum(g for g, row in zip(gaps, trace[1:]) if row["removed"]),
                input_growth=usage[-1]["input"] - usage[0]["input"])


def _tools(trace):
    tools = [t for row in trace for t in row["tools"]]
    polls = [t for t in tools if t["name"] == "poll_command"]
    commands = [t for t in tools if t["name"] == "run_command"]
    categories = Counter(t.get("category", "unknown") for t in commands)
    programs = Counter(p for t in commands for p in t.get("programs", []))
    projected = [t for t in tools if "projected" in t]
    pure = sum(bool(row["tools"]) and all(t["name"] == "poll_command" for t in row["tools"]) for row in trace)
    return dict(poll_rounds=pure, polls=len(polls), terminal=sum(bool(t.get("terminal")) for t in polls),
                empty=sum(bool(t.get("empty")) for t in polls), commands=len(commands),
                command_only=sum(bool(t.get("command_only")) for t in commands),
                unclassified=sum("background" not in t for t in commands),
                background=sum(bool(t.get("background")) for t in commands),
                running=sum(bool(t.get("running")) for t in commands),
                background_ms=sum(t["ms"] for t in commands if t.get("background")),
                rg=programs["rg"], sed=programs["sed"], shell_reads=categories["read"] + categories["search"],
                tests=categories["test"], test_exit0=sum(t.get("category") == "test" and t.get("exit") == 0 for t in commands),
                dedicated=sum(t["name"] in ("read_file", "search_text") for t in tools),
                lines=sum(t.get("lines", 0) for t in tools), repeated=sum(t.get("repeated", 0) for t in tools),
                tools=len(tools), truncated=sum(t["truncated"] for t in tools), observed=len(projected),
                raw=sum(t["raw"] for t in projected), projected=sum(t["projected"] for t in projected))


def _progress(trace, grades, final):
    if not grades or grades[0] is not False or not all(type(g) is bool for g in grades):
        raise ValueError("Missing grades or invalid empty patch control")
    indices = [r.get("patch", 0) for r in trace]
    if any(type(i) is not int or not 0 <= i < len(grades) for i in [final, *indices]):
        raise ValueError("Ungraded checkpoint")
    first = next((n for n, i in enumerate(indices, 1) if grades[i]), None)
    return dict(resolved=int(grades[final]), patches=len(grades) - 1,
                first_change=next((n for n, i in enumerate(indices, 1) if i), None),
                first_test=next((n for n, row in enumerate(trace, 1)
                                 if any(t.get("category") == "test" for t in row["tools"])), None),
                first_pass=first, after_pass=len(trace) - first if first else None)


def summarize(run):
    trace = run["trace"]
    if not (re.fullmatch(r"[a-zA-Z0-9_.-]+__[\w-]+-\d+", run["iid"]) and run["group"] in tuple("ABCDEFG")
            and re.fullmatch(r"[\w.-]+", run["model"]) and run["stop"] in ("complete", "limit", "awaiting_model")):
        raise ValueError("Unexpected run metadata")
    result = dict(iid=run["iid"], model=run["model"], group=run["group"], stop=run["stop"], seconds=run["seconds"],
                  **_traffic(run["meter"], trace), **_tools(trace), **_progress(trace, run["grades"], run["final"]))
    if any(v is not None and type(v) not in (int, float) for k, v in result.items()
           if k not in ("iid", "model", "group", "stop")):
        raise ValueError("Non-numeric metric")
    return result


def validate(rows):
    cases = Counter((r["iid"], r["model"], r["group"]) for r in rows)
    expected = {(i, m, g) for i in {r["iid"] for r in rows} for m in {r["model"] for r in rows} for g in "ABCDEFG"}
    if not cases or cases != Counter(expected):
        raise ValueError("Incomplete or duplicate matrix")


def totals(rows):
    fields = ("resolved rounds retries uncached output seconds breaks gap large_gaps broken_gap poll_rounds "
              "polls empty terminal commands background running rg sed dedicated").split()
    return {k: round(sum(r[k] for r in rows), 2) for k in fields}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Private run directory or published case JSONL")
    parser.add_argument("--export", type=Path)
    args = parser.parse_args()
    if args.source.is_dir():
        runs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(args.source.glob("*.json"))]
        if len({(d["iid"], d["prompt_sha"]) for d in runs}) != len({d["iid"] for d in runs}):
            parser.error("Mismatched prompts")
        rows = [summarize(run) for run in runs]
    else:
        if args.export:
            parser.error("Export only from raw counters")
        rows = [json.loads(line) for line in args.source.read_text(encoding="utf-8").splitlines()]
    validate(rows)
    if args.export:
        with args.export.open("x", encoding="utf-8", newline="\n") as output:
            for row in rows:
                print(json.dumps(row, separators=(",", ":"), allow_nan=False), file=output)
    for model in [*sorted({r["model"] for r in rows}), None]:
        for group in "ABCDEFG":
            subset = [r for r in rows if r["group"] == group and model in (None, r["model"])]
            print(model or "all", group, len(subset), totals(subset))


if __name__ == "__main__":
    main()
