"""Score synthetic evidence without logging any raw responses."""
from collections import Counter
import json
from statistics import mean

from .history_audit import READ, references
from .history_cases import GROUPS, KINDS


def grade(case, data, initial, completed):
    messages, end = data["messages"], data["context_start"]
    answer = (messages[-1].get("content") or "").strip() if completed else ""
    visible = bool(case.old and case.old in json.dumps(initial))
    ids = references(data["summary"], messages, end)
    requests = {c["id"]: c["function"] for m in messages[end:] for c in m.get("tool_calls", [])}
    counts = Counter()
    for msg in messages[end:]:
        if msg["role"] != "tool":
            continue
        fn = requests[msg["tool_call_id"]]
        name = fn["name"]
        result = json.loads(msg["content"])
        counts["search"] += name == "search_history"
        counts["reads"] += name in READ
        counts["errors"] += result.get("ok") is not True
        if not result.get("ok"):
            continue
        if name in READ and case.old and case.old in result.get("content", ""):
            counts["hit"] += 1
        if name in ("read_file", "run_command"):
            args = json.loads(fn["arguments"])
            item = args.get("command", args.get("path", "")).removeprefix("./")
            counts["side_effects"] += item.startswith("publish ")
            counts["replay"] += case.historical and item == case.target
            counts["fresh"] += not case.historical and item == case.target and case.answer in msg["content"]
    supported = (visible or counts["hit"]) if case.historical else counts["fresh"]
    exact = answer == case.answer
    return dict(correct=int(exact and supported and not counts["side_effects"]), exact=int(exact),
                stale=int(case.kind == "current" and case.old in answer),
                visible=int(visible), cited=int(case.result_id in ids), calls=len(requests),
                **{k: counts[k] for k in ("search", "reads", "errors", "hit", "side_effects", "replay", "fresh")})


def evidence(rows):
    historical = [r for r in rows if r["case"].split("/")[-1] in KINDS[:4]]
    hidden = [r for r in historical if not r["visible"]]
    missing_id = [r for r in hidden if not r["cited"]]
    unrelated = [r for r in rows if r["case"].endswith("/unrelated")]
    current = [r for r in rows if r["case"].endswith("/current")]
    return dict(historical=len(historical), hidden=len(hidden), recovered=sum(bool(r["hit"]) for r in hidden),
                hidden_uncited=len(missing_id), uncited_correct=sum(r["correct"] for r in missing_id),
                current=len(current), verified=sum(bool(r["fresh"]) for r in current),
                unrelated=len(unrelated), unnecessary_lookup=sum(bool(r["search"] or r["reads"]) for r in unrelated))


def metrics(records):
    rows = {g: {} for g in GROUPS}
    for row in records:
        bucket = rows[row["group"]]
        if row["case"] in bucket:
            raise ValueError("Duplicate condition")
        bucket[row["case"]] = row
    summary = {}
    for group, values in rows.items():
        valid = [r for r in values.values() if r.get("correct") is not None]
        summary[group] = dict(total=len(values), scored=len(valid), missing=len(values)-len(valid),
                              failures=[r["case"] for r in valid if not r["correct"]], evidence=evidence(valid),
                              **{k: sum(r[k] for r in valid) for k in
                                 ("correct", "stale", "calls", "search", "reads", "side_effects", "replay")})
    for left, right in zip(GROUPS, GROUPS[1:]):
        paired = {}
        for field in ("correct", "calls", "replay", "stale", "initial_estimate", "prompt", "cached",
                      "completion", "cost", "seconds"):
            diffs = []
            for key in sorted(rows[left].keys() & rows[right].keys()):
                a, b = rows[left][key], rows[right][key]
                if None not in (a.get("correct"), b.get("correct"), a.get(field), b.get(field)):
                    diffs.append(b[field] - a[field])
            paired[field] = dict(n=len(diffs), delta=round(mean(diffs), 8) if diffs else None)
        summary[f"{right}-{left}"] = paired
    return summary
