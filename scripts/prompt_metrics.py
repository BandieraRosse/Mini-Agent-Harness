"""Local comparison of sanitized prompt benchmark rows."""
import re


def summarize(rows):
    result = {}
    for key in ("prompt", "completion", "cached", "reasoning"):
        values = [row[key] for row in rows]
        result[key] = sum(values) if values and None not in values else None
    return result


def values_match(reply, expected):
    plain = re.sub(r"[`*_]{2,}|[`]", "", reply)
    for assignment in expected:
        key, value = assignment.split("=")
        matches = re.findall(rf"\b{key}\b[ \t]*(?:[=:：|][ \t]*)?([+-]?\d+(?:\.\d+)?)\b", plain)
        if set(matches) != {value}:
            return False
    return True


def totals(rows, rates):
    counts = summarize(rows)
    prompt, cached, output = (counts[k] for k in ("prompt", "cached", "completion"))
    cost = None
    if rates and None not in (prompt, cached, output) and cached <= prompt:
        cost = round((cached * rates[0] + (prompt - cached) * rates[1] + output * rates[2]) / 1e6, 10)
    return dict(**counts, estimated_cny=cost,
                cache_percent=round(100 * cached / prompt, 2) if prompt and cached is not None else None,
                passed=sum(r["passed"] for r in rows), attempted=len(rows),
                seconds=round(sum(r["seconds"] for r in rows), 2),
                requests=sum(r["requests"] for r in rows), calls=sum(r["calls"] for r in rows))


def compare(rows, rates, task_count):
    variants = ("baseline", "current")
    expected = {(v, i) for v in variants for i in range(1, task_count + 1)}
    pairs = {r["pair"] for r in rows}
    complete = sorted(p for p in pairs if {
        (r["variant"], r["task"]) for r in rows if r["pair"] == p and r["passed"]
    } == expected)
    matched = {v: totals([r for r in rows if r["variant"] == v and r["pair"] in complete], rates)
               for v in variants}
    old, new = matched.values()
    delta = {k: round(100 * (new[k] / old[k] - 1), 2) if old[k] and new[k] is not None else None
             for k in ("prompt", "completion", "seconds", "requests", "calls", "estimated_cny")}
    return dict(rates_cny_per_million=rates, total=totals(rows, rates),
                by_variant={v: totals([r for r in rows if r["variant"] == v], rates) for v in variants},
                matched_pairs=complete, matched=matched, change_percent=delta)
