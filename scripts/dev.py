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
COMPLEXITY = ("scripts/check_complexity.py",)
TASKS = {
    "complexity": [COMPLEXITY],
    "test": [("-m", *TESTS)],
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
    parser.add_argument("task", choices=["run", "install", "dev", *TASKS])
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments passed to miniagent for run")
    options = parser.parse_args(argv)
    task = options.task
    if options.args and task != "run":
        parser.error("only run accepts additional arguments")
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
