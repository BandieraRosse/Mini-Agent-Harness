"""Run unittest groups concurrently, isolating mocks and process state per interpreter."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter


FAST = (
    "tests.test_goals", "tests.test_tool_protocol", "tests.test_read_snapshots", "tests.test_config",
    "tests.test_dev", "tests.test_audit", "tests.test_release", "tests.test_responses_custom_tools", "tests.test_run_tests",
    "tests.test_core.AgentTests.test_interrupt_repairs_current_and_remaining_calls_and_resume_does_not_replay",
    "tests.test_core.AgentTests.test_duplicate_call_ids_rejected_without_action",
    "tests.test_core.AgentTests.test_automatic_compaction_respects_experiment_overrides_and_clears_projection",
    "tests.test_cli.CLITests.test_noninteractive_denies_mutation_and_shell_but_returns_observations",
)
# Keep the real worker handoffs away from competing process-heavy suites.
EXCLUSIVE = {"tests.test_terminal_channel", "tests.test_reattach"}
# Start the slowest modules first (see test-profile), distributing them across workers.
HEAVY = ("tests.test_processes", "tests.test_turn_lifecycle", "tests.test_terminal_tasks",
         "tests.test_terminal_rendering", "tests.test_terminal_selection", "tests.test_terminal_live",
         "tests.test_terminal_approval", "tests.test_file_discovery")
DISCOVER = ("discover", "-s", "tests", "-q")


def full_targets():
    # The repository uses flat test modules. Fall back to native discovery for packages.
    root = Path("tests")
    files = sorted(root.glob("test*.py"))
    if any(root.glob("*/__init__.py")) or not all(p.stem.isidentifier() for p in files):
        return ()
    return tuple(f"tests.{p.stem}" for p in files)


def groups(targets, jobs):
    # Never split a module's setUpModule / setUpClass across workers.
    modules = {}
    for target in targets:
        module = ".".join(target.split(".")[:2])
        modules.setdefault(module, []).append(target)
    regular = [name for name in modules if name not in EXCLUSIVE]
    regular.sort(key=lambda name: HEAVY.index(name) if name in HEAVY else len(HEAVY))
    shards = [[] for _ in range(min(jobs, len(regular)))]
    for index, name in enumerate(regular):
        shards[index % len(shards)].extend(modules[name])
    alone = [target for name in modules if name in EXCLUSIVE for target in modules[name]]
    return shards, alone


def run_group(names):
    return subprocess.run([sys.executable, "-m", "unittest", "-q", *names],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def run(targets, jobs):
    if jobs == 1 or not targets:
        args = ("-q", *targets) if targets else DISCOVER
        return subprocess.run([sys.executable, "-m", "unittest", *args]).returncode
    started = perf_counter()
    shards, alone = groups(targets, jobs)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = list(pool.map(run_group, shards))
    if alone:
        results.append(run_group(alone))
    # Report every failure in stable order; never retry or hide a failed shard.
    status = 0
    for index, result in enumerate(results, 1):
        print(f"Group {index}/{len(results)} (exit {result.returncode})", flush=True)
        sys.stdout.buffer.write(result.stdout)
        sys.stdout.flush()
        status = status or result.returncode
    print(f"{len(results)} groups in {perf_counter() - started:.3f}s")
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=os.environ.get("TEST_JOBS", "2"))
    parser.add_argument("--full", action="store_true")
    parser.add_argument("targets", nargs="*")
    args = parser.parse_args(argv)
    if not 1 <= args.jobs <= 8:
        parser.error("--jobs must be between 1 and 8")
    if args.full and args.targets:
        parser.error("--full does not accept explicit targets")
    if args.full:
        return run(full_targets() if args.jobs > 1 else (), args.jobs)
    return run(args.targets or FAST, args.jobs)


if __name__ == "__main__":
    sys.exit(main())
