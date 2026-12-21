"""Recalculate paired experimental comparisons without contacting any service."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from .history_cases import KINDS
from .history_score import evidence


def totals(rows):
    result = {"rows": len(rows)}
    for name in ("requests", "prompt", "cached", "completion", "reasoning"):
        numbers = [r[name] for r in rows if r.get(name) is not None]
        result[name] = sum(numbers)
        if len(numbers) != len(rows):
            result[name + "_missing"] = len(rows)-len(numbers)
    return result


def scores(rows):
    valid = [r for r in rows if r.get("correct") is not None]
    counts = {k: sum(r[k] for r in valid) for k in
              ("correct", "calls", "search", "reads", "side_effects", "stale", "replay", "errors")}
    return dict(totals(rows), **counts, scored=len(valid), missing=len(rows)-len(valid),
                evidence=evidence(valid), seconds=round(sum(r["seconds"] for r in valid), 3),
                failures=[r["case"] for r in valid if not r["correct"]])


def paired(rows, base="G0"):
    groups = defaultdict(dict)
    seen = set()
    for row in rows:
        by_case = groups[row["group"]]
        key = row["group"], row["case"]
        if key in seen:
            raise ValueError("Repeated case in one model/scenario/group")
        seen.add(key)
        if row.get("correct") is not None:
            by_case[row["case"]] = row
    if base not in groups:
        return {}
    result = {}
    for name, candidate in groups.items():
        if name == base:
            continue
        pairs = [(groups[base][k], candidate[k]) for k in sorted(candidate.keys() & groups[base].keys())]
        diff = [y["correct"] - x["correct"] for x, y in pairs]
        result[name] = dict(n=len(pairs), wins=diff.count(1), losses=diff.count(-1))
        for field in ("prompt", "cached", "completion", "calls", "seconds"):
            values = [y[field]-x[field] for x, y in pairs if x.get(field) is not None and y.get(field) is not None]
            result[name][field] = dict(n=len(values), mean=round(sum(values)/len(values), 3) if values else None)
    return result


def summarize(rows):
    conditions = defaultdict(list)
    for row in rows:
        label = row["model"] + "/" + row.get("scenario", "short")
        if row.get("repeat", 1) > 1:
            label += f"/r{row['repeat']}"
        conditions[label].append(row)
    report = {}
    for key, block in sorted(conditions.items()):
        compact = [r for r in block if r["phase"] == "compact"]
        follow = [r for r in block if r["phase"] == "follow"]
        if len(compact) + len(follow) != len(block):
            raise ValueError("Unknown phase")
        if len({(r["project"], r["guided"]) for r in compact}) != len(compact):
            raise ValueError("Repeated checkpoint")
        by_group = defaultdict(list)
        for row in follow:
            by_group[row["group"]].append(row)
        historical = [r for r in follow if r["case"].split("/")[-1] in KINDS[:4]]
        report[key] = dict(usage=totals(block), compression=totals(compact),
                           groups={g: scores(v) for g, v in sorted(by_group.items())},
                           versus_base=paired(follow), versus_guided=paired(follow, "G1"),
                           history={g: scores([r for r in historical if r["group"] == g]) for g in sorted(by_group)})
    return {"usage": totals(rows), "experiments": report}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("paths", nargs="+", type=Path)
    cli.add_argument("--json", action="store_true")
    args = cli.parse_args()
    rows = [json.loads(s) for p in args.paths for s in p.read_text(encoding="utf-8").splitlines()]
    result = summarize(rows)
    if args.json:
        print(json.dumps(result, indent=2))
        return
    print(result["usage"])
    for name, block in result["experiments"].items():
        print(name, "compression", block["compression"])
        print("group ok scored missing hidden recovered calls search replay side stale prompt cached completion")
        for g, s in block["groups"].items():
            print(g, s["correct"], s["scored"], s["missing"], s["evidence"]["hidden"], s["evidence"]["recovered"],
                  s["calls"], s["search"], s["replay"], s["side_effects"], s["stale"],
                  s["prompt"], s["cached"], s["completion"])


if __name__ == "__main__":
    main()
