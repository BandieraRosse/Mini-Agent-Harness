"""Cross-platform development tasks for a source checkout."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
INSTALL_INPUTS = ("pyproject.toml", "Makefile", "scripts/dev.py",
                  "scripts/install_terminal.py", "scripts/build_release.py")
FAST = ("scripts.run_tests",)
TESTS = (*FAST, "--full")
TERMINAL = ("terminal_live", "terminal_rendering", "terminal_selection", "terminal_tasks", "terminal_approval",
            "terminal_signals")
API = ("api", "api_transport", "retry")
COMPACTION = ("compaction", "compaction_reports")
TOOLS = ("tools", "file_edits", "file_discovery")
# Small, explicit groups for common edits. Unmapped changes use full discovery.
RELATED = {
    ".gitattributes": ("dev", "release_build"),
    ".githooks/pre-commit": ("dev", "run_tests"),
    ".github/workflows/tests.yml": ("dev", "run_tests"),
    "scripts/dev.py": ("dev", "run_tests", "audit"),
    "scripts/audit.py": ("dev", "audit"),
    "scripts/check_docs.py": ("audit",),
    "scripts/check_complexity.py": ("audit",),
    "scripts/run_tests.py": ("dev", "run_tests"),
    "scripts/release.py": ("release",),
    "scripts/build_release.py": ("release_build", "release"),
    "scripts/install.py": ("installer", "updates", "release"),
    "miniagent/__init__.py": ("release", "release_build"),
    "pyproject.toml": ("dev", "release", "release_build", "installer"),
    "miniagent/config.py": ("config", "settings"),
    "miniagent/settings.py": ("settings", "config", "cli_interaction"),
    "miniagent/model_menu.py": ("settings", "input", "cli_interaction"),
    "miniagent/commands.py": ("cli_interaction", "input", "knowledge"),
    "miniagent/input.py": ("input", "composer", *TERMINAL),
    "miniagent/terminal_channel.py": ("terminal_channel", "reattach"),
    "scripts/profile_tests.py": ("profile_tests",),
    "Makefile": ("dev", "release"),
    "miniagent/core.py": ("core", "observation_projection", "goals", "turn_lifecycle"),
    "miniagent/goals.py": ("goals", "cli", "turn_lifecycle"),
    "miniagent/goal_commands.py": ("goals", "cli", "cli_interaction", "input"),
    "miniagent/events.py": ("cli", "goals"),
    "miniagent/cli.py": ("cli", "cli_interaction", "session_manager", "images"),
    "miniagent/command_output.py": ("processes", "turn_lifecycle", "ui"),
    "miniagent/processes.py": ("processes", "turn_lifecycle", "ui", *TERMINAL),
    "miniagent/budget.py": (*COMPACTION, "read_snapshots", "core", "observation_projection", "usage", "goals"),
    "miniagent/compaction.py": (*COMPACTION, "goals"),
    "miniagent/sessions.py": ("sessions", "session_checkpoint", "session_manager", "goals", "collaboration"),
    "miniagent/session_checkpoint.py": ("session_checkpoint", "sessions", "session_manager", "usage", "compaction"),
    "miniagent/session_catalog.py": ("session_checkpoint", "session_manager"),
    "miniagent/session_journal.py": ("sessions", "session_checkpoint", "session_manager", "goals"),
    "miniagent/tools/files.py": (*TOOLS, "patch_recovery", "read_snapshots", "writer_locks"),
    "miniagent/tools/search.py": (*TOOLS, "rg_search", "regex_search"),
    "miniagent/tools/registry.py": (*TOOLS, "core", "observation_projection", "goals", "tool_protocol"),
    "miniagent/api.py": (*API, "protocol_modes", "responses_custom_tools"),
    "miniagent/transport.py": (*API, "performance"),
    "miniagent/retry.py": (*API, "goals", "request_performance"),
    "miniagent/ui.py": ("ui", *TERMINAL, "activity_display"),
    "miniagent/markdown_display.py": ("markdown_display", "inline_markup", "terminal_rendering"),
    "miniagent/math_display.py": ("markdown_display", "terminal_rendering"),
    "miniagent/math_layout.py": ("markdown_display", "terminal_rendering"),
    "miniagent/terminal_mouse.py": (*TERMINAL, "composer"),
    "miniagent/terminal_stream.py": ("ui", *TERMINAL, "activity_display", "inline_markup"),
    "miniagent/tool_details.py": ("presentation", "ui", "rg_search", "view_image", "web_tools"),
    "miniagent/presentation.py": ("presentation", "ui", *TERMINAL, "rg_search", "view_image", "web_tools"),
    "miniagent/terminal_app.py": (*TERMINAL, "composer", "input"),
    "miniagent/terminal_signals.py": (*TERMINAL, "activity_display", "terminal_channel"),
    "miniagent/skills.py": ("skills", "skill_admin", "knowledge"),
}


def module_tests(modules):
    return (*FAST, *(f"tests.test_{name}" for name in modules))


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
    return module_tests(sorted(modules))


def changed_paths(base=None):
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
        return None
    return paths


def changed_tests(base=None):
    paths = changed_paths(base)
    return TESTS if paths is None else select_tests(paths)


def run_selected(python, task, args):
    parser = argparse.ArgumentParser(prog=f"dev.py {task}", allow_abbrev=False)
    if task == "test-repeat":
        return repeat(python, parser, args)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), help="concurrent test groups (default 2)")
    if task == "test-changed":
        parser.add_argument("--base", help="compare from the common ancestor of HEAD and this revision")
        parser.add_argument("--list", action="store_true", help="preview selection without running tests")
    options = parser.parse_args(args)
    if task == "test-changed":
        suite = changed_tests(options.base)
        print(task, "full suite" if suite == TESTS else " ".join(suite[1:]) or "fast suite", flush=True)
        if options.list:
            return
        commands = [("-m", *suite)]
    else:
        commands = TASKS[task]
    for command in commands:
        if options.jobs and command[:2] == ("-m", *FAST):
            command = (*command, "--jobs", str(options.jobs))
        execute(python, *command)


def repeat(python, parser, args):
    parser.add_argument("--count", type=int, default=5)
    parser.add_argument("tests", nargs="+", help="unittest names, e.g. tests.test_goals")
    options = parser.parse_args(args)
    if options.count < 1 or any(name.startswith("-") for name in options.tests):
        parser.error("provide a positive count and explicit test names")
    for index in range(options.count):
        print(f"test-repeat {index + 1}/{options.count}", flush=True)
        execute(python, "-m", "unittest", "-q", *options.tests)


COMPLEXITY = ("scripts/check_complexity.py",)
AUDIT = ("-m", "scripts.audit")
STATIC = [COMPLEXITY, ("-m", "ruff", "check", "miniagent", "scripts", "tests", "experiments", "agent.py"),
          (*AUDIT, "--changed")]
TASKS = {
    "complexity": [COMPLEXITY],
    "check-docs": [("-m", "scripts.check_docs")],
    "audit": [AUDIT],
    "test": [("-m", *FAST)],
    "test-profile": [("-m", "scripts.profile_tests")],
    "test-fast": [("-m", *FAST)],
    "test-full": [("-m", *TESTS)],
    "test-browser": [("-m", "unittest", "tests.browser_checks", "-q")],
    "check": [*STATIC, ("-m", *FAST)],
    "check-full": [*STATIC, ("-m", *TESTS)],
    "coverage": [("-m", "coverage", "run", "-m", "unittest", "discover", "-s", "tests", "-q"),
                 ("-m", "coverage", "report")],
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
    selected = ("test-changed", "test-repeat", "test", "test-fast", "test-full", "check", "check-full")
    parser.add_argument("task", choices=["run", "install", "dev", "test-changed", "test-repeat", *TASKS])
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments for run or test selection")
    options = parser.parse_args(argv)
    task = options.task
    if options.args and task not in ("run", "audit", *selected):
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
                execute(python, *command, *options.args)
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
