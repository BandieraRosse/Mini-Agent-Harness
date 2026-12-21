"""Billable, isolated model runs. Append only scores to a new result file."""
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import replace
import json
from pathlib import Path

from .history_benchmark import LimitedClient, Script, follow, freeze, trial
from .history_cases import GROUPS, Project

MODELS = ("gemini-4-neon-xhigh", "gemini-4-hydrogen-xhigh", "gpt-6.3-astra")


def blind(project, index_limit=0):
    # Run the actual rebuilder with a fixed, non-informative handoff for every group.
    snap, _ = freeze(project, Script(project, False), False, None)
    if snap is None or any(i > 1 for i, _ in snap["context_refs"]):
        raise ValueError("Expected all tool results to be archived")
    if index_limit:
        # Read the same sanitized metadata in pages, without sending tool calls.
        with trial(Script(project, False), project, "G2") as agent:
            agent.session.data = snap
            items, args = [], {"limit": 10}
            while len(items) < index_limit:
                page = agent.tools.execute("search_history", args)
                items.extend(page["items"])
                if "next_before" not in page:
                    break
                args["before"] = page["next_before"]
        rows = [f"#{row['id']} {row['preview']}" for row in items]
        label = "最近十条" if len(project.ids) > len(items) else ""
        snap["summary"] += f"\n{label}历史工具结果索引（# 为 read_history 的结果 ID）\n" + "\n".join(rows)
    return {False: snap, True: snap}


def checkpoints(project, model, groups, emit, scenario):
    if scenario in ("blind", "deep"):
        return blind(project, {"G4": 10, "G5": 50}.get(groups[0], 0))
    snapshots = {}
    for guided in (False, True):
        if not any((g != "G0") == guided for g in groups):
            continue
        client = LimitedClient(5, model)
        if scenario == "batch":
            client.config = replace(client.config, max_tokens=5000)
        snap, info = freeze(project, client, guided, None, scenario=scenario)
        emit(dict(info, phase="compact", project=project.name, guided=guided,
                  retained=len(snap["context_refs"]) if snap else None))
        if snap is None:
            return {}
        snapshots[guided] = snap
    return snapshots


def jobs(project, groups):
    for i, case in enumerate(project.cases()):
        offset = i % len(groups)
        for group in groups[offset:] + groups[:offset]:
            yield case, group


def run_project(project, model, groups, workers, emit, scenario="short"):
    snapshots = checkpoints(project, model, groups, emit, scenario)
    if not snapshots:
        return False

    def evaluate(case, group):
        return follow(project, case, group, snapshots[group != "G0"], LimitedClient(5, model), None)

    failures = 0
    pending = iter(jobs(project, groups))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = set()
        while True:
            while failures < 3 and len(tasks) < workers:
                job = next(pending, None)
                if job is None:
                    break
                tasks.add(pool.submit(evaluate, *job))
            if not tasks:
                return failures < 3
            done, tasks = wait(tasks, return_when=FIRST_COMPLETED)
            for task in done:
                row = task.result()
                emit(dict(row, phase="follow"))
                failures += row["correct"] is None
                if row.get("http") in (401, 403, 429):
                    failures = 3


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--model", required=True, choices=MODELS)
    cli.add_argument("--projects", type=int, nargs="+", choices=range(4), required=True)
    cli.add_argument("--groups", choices=(*GROUPS, "G4", "G5"), nargs="+", default=list(GROUPS))
    cli.add_argument("--scenario", choices=("short", "blind", "deep", "handoff", "batch"), default="short")
    cli.add_argument("--workers", type=int, choices=range(1, 5), default=2)
    cli.add_argument("--repeat", type=int, choices=(1, 2, 3), default=1, help="replicate label for this run")
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    if {"G4", "G5"}.intersection(args.groups) and (len(args.groups) != 1 or args.scenario not in ("blind", "deep")):
        cli.error("Index groups use a separate fixed checkpoint in blind or deep. Specify G4 or G5 alone.")
    if len(set(args.groups)) != len(args.groups) or len(set(args.projects)) != len(args.projects):
        cli.error("Repeated conditions")
    with args.out.open("x", encoding="utf-8") as f:
        def emit(row):
            line = json.dumps(dict(row, model=args.model, scenario=args.scenario, repeat=args.repeat), separators=(",", ":"))
            print(line, file=f, flush=True)
            print(line, flush=True)

        for i in args.projects:
            project = Project(i)
            if args.scenario == "deep":
                project.extend_archive()
            elif args.scenario == "batch":
                project.batch()
            if not run_project(project, args.model, args.groups, args.workers, emit, args.scenario):
                raise SystemExit("Stopped after compression failure or service errors")


if __name__ == "__main__":
    main()
