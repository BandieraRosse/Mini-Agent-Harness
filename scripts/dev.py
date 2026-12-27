"""Cross-platform development tasks for a source checkout."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
INSTALL_INPUTS = ("pyproject.toml", "Makefile", "scripts/dev.py",
                  "scripts/install_terminal.py", "scripts/build_release.py")
TESTS = ("unittest", "discover", "-s", "tests", "-q")
FAST_MODULES = ("dev", "config", "core", "goals", "cli", "read_snapshots", "tool_protocol",
                "patch_recovery", "responses_custom_tools", "activity_display", "presentation")
# Small, explicit groups for common edits. Unmapped changes use full discovery.
RELATED = {
    "scripts/dev.py": ("dev",),
    "scripts/profile_tests.py": ("profile_tests",),
    "Makefile": ("dev",),
    "miniagent/core.py": ("core", "goals", "turn_lifecycle"),
    "miniagent/goals.py": ("goals", "cli", "turn_lifecycle"),
    "miniagent/goal_commands.py": ("goals", "cli", "cli_interaction", "input"),
    "miniagent/events.py": ("cli", "goals"),
    "miniagent/cli.py": ("cli", "cli_interaction", "session_manager", "images"),
    "miniagent/processes.py": ("processes", "turn_lifecycle", "ui", "terminal_live"),
    "miniagent/budget.py": ("compaction", "read_snapshots", "core", "usage", "goals"),
    "miniagent/compaction.py": ("compaction", "goals"),
    "miniagent/sessions.py": ("sessions", "session_manager", "goals", "collaboration"),
    "miniagent/session_journal.py": ("sessions", "session_manager", "goals"),
    "miniagent/tools/files.py": ("tools", "patch_recovery", "read_snapshots", "writer_locks"),
    "miniagent/tools/search.py": ("tools", "rg_search", "regex_search"),
    "miniagent/tools/registry.py": ("tools", "core", "goals", "tool_protocol"),
    "miniagent/api.py": ("api", "protocol_modes", "responses_custom_tools"),
    "miniagent/transport.py": ("api", "performance"),
    "miniagent/ui.py": ("ui", "terminal_live", "activity_display"),
    "miniagent/terminal_app.py": ("terminal_live", "composer", "input"),
    "miniagent/skills.py": ("skills", "skill_admin", "knowledge"),
}


def module_tests(modules):
    return ("unittest", "-q", *(f"tests.test_{name}" for name in modules))


def select_tests(paths):
    modules = set()
    for path in sorted(paths):
        if path in RELATED:
            modules.update(RELATED[path])
        elif path.startswith("tests/test_") and path.endswith(".py"):
            name = path[len("tests/test_"):-3]
            if not name.isidentifier() or not (ROOT / path).is_file():
                return TESTS
            modules.add(name)
        elif path not in {"README.md", "CHANGELOG.md", "AGENTS.md"} and not (
                path.startswith("docs/") and path.endswith(".md")):
            return TESTS
    return module_tests(sorted(modules) or FAST_MODULES)


def changed_tests(base=None):
    paths = set()
    try:
        revision = "HEAD"
        if base is not None:
            revision = subprocess.check_output(
                ["git", "merge-base", "--", "HEAD", base], cwd=ROOT).strip().decode("ascii")
        for args in (("diff", "--no-renames", "--name-only", "-z", revision, "--"),
                     ("ls-files", "-z", "--others", "--exclude-standard")):
            output = subprocess.check_output(["git", *args], cwd=ROOT)
            paths.update(os.fsdecode(path) for path in output.split(b"\0") if path)
    except (OSError, subprocess.CalledProcessError):
        return TESTS
    return select_tests(paths)


def run_selected(python, task, args):
    parser = argparse.ArgumentParser(prog=f"dev.py {task}", allow_abbrev=False)
    if task == "test-changed":
        parser.add_argument("--base", help="compare from the common ancestor of HEAD and this revision")
        parser.add_argument("--list", action="store_true", help="preview selection without running tests")
        options = parser.parse_args(args)
        suite = changed_tests(options.base)
        print(task, "full suite" if suite == TESTS else " ".join(suite[2:]), flush=True)
        if not options.list:
            execute(python, "-m", *suite)
        return
    parser.add_argument("--count", type=int, default=5)
    parser.add_argument("tests", nargs="+", help="unittest names, e.g. tests.test_goals")
    options = parser.parse_args(args)
    if options.count < 1 or any(name.startswith("-") for name in options.tests):
        parser.error("provide a positive count and explicit test names")
    for index in range(options.count):
        print(f"{task} {index + 1}/{options.count}", flush=True)
        execute(python, "-m", "unittest", "-q", *options.tests)


COMPLEXITY = ("scripts/check_complexity.py",)
TASKS = {
    "complexity": [COMPLEXITY],
    "test": [("-m", *TESTS)],
    "test-profile": [("-m", "scripts.profile_tests")],
    "test-fast": [("-m", *module_tests(FAST_MODULES))],
    "test-browser": [("-m", "unittest", "tests.browser_checks", "-q")],
    "check": [COMPLEXITY, ("-m", "ruff", "check", "miniagent", "scripts", "tests", "agent.py"),
              ("-m", *TESTS)],
    "coverage": [("-m", "coverage", "run", "-m", *TESTS), ("-m", "coverage", "report")],
}


def execute(python, *args):
    # Inherit the terminal directly, including interactive input and Ctrl+C.
    subprocess.run([str(python), *args], cwd=ROOT, check=True)


def install(venv, python, force):
    stamp = venv / ".installed"
    if not force and python.is_file() and stamp.is_file():
        installed = stamp.stat().st_mtime_ns
        if all((ROOT / name).stat().st_mtime_ns <= installed for name in INSTALL_INPUTS):
            return
    if not python.is_file():
        execute(sys.executable, "-m", "venv", str(venv))
    execute(python, "scripts/install_terminal.py")
    stamp.touch()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--venv", default=os.environ.get("VENV") or ".venv",
                        help="virtual environment directory relative to the checkout (default: .venv)")
    selected = ("test-changed", "test-repeat")
    parser.add_argument("task", choices=["run", "install", "dev", *selected, *TASKS])
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments for run, test-changed or test-repeat")
    options = parser.parse_args(argv)
    task = options.task
    if options.args and task not in ("run", *selected):
        parser.error(f"{task} does not accept additional arguments")
    venv = ROOT / Path(options.venv).expanduser()
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    try:
        if task in ("install", "run", "dev"):
            install(venv, python, force=task == "install")
        elif not python.is_file():
            parser.error(f"{python} not found. Run python scripts/dev.py dev first with the same --venv.")
        if task == "run":
            execute(python, "-m", "miniagent", *options.args)
        elif task == "dev":
            execute(python, "-m", "pip", "install", "-e", ".[dev]")
        elif task in selected:
            run_selected(python, task, options.args)
        else:
            for command in TASKS.get(task, ()):
                execute(python, *command)
    except subprocess.CalledProcessError as error:
        return error.returncode
    except OSError as error:
        print(f"{task}: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
