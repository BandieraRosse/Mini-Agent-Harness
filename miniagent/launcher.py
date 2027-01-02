"""Lightweight entry point that avoids importing the full CLI in the foreground launcher."""

import os
import sys
from pathlib import Path

from . import __version__

_SUBCOMMANDS = frozenset({"skill", "web", "login", "logout", "login-status"})
_BOOL_FLAGS = frozenset({
    "--clarify", "--no-auto-title", "--manager", "--no-update-check", "--verbose",
    "--update-plan", "--enable-rag", "--search", "--no-search",
    "--trust", "--ask", "--read-only", "--no-auto-skills", "--phase-diagnostics",
})
_VALUE_FLAGS = frozenset({
    "--max-questions", "--idle-timeout", "--heartbeat", "--disconnect",
    "-i", "--image", "--media", "--vision", "-C", "--workspace",
    "--provider", "--api-mode", "--grammar", "--reasoning-effort",
    "--thinking-display", "--search-mode", "--model", "--base-url",
    "--timeout", "--max-rounds", "--max-output-tokens",
    "--context-tokens", "--context-chars", "--view",
})
_PERM_FLAGS = frozenset({"--trust", "--ask", "--read-only"})
_ACCESS_FLAGS = frozenset({"--resume", "--view"})


def _parse_option(arguments, index):
    token = arguments[index]
    if token.startswith("--") and "=" in token:
        flag, value = token.split("=", 1)
        return flag, value, index + 1, True
    return token, None, index + 1, False


def _mark_once(state, key):
    if state[key]:
        return False
    state[key] = True
    return True


def _consume_value_flag(arguments, flag, inline, next_idx, has_inline, state):
    if flag in _ACCESS_FLAGS and not _mark_once(state, "access"):
        return None
    if not has_inline and next_idx >= len(arguments):
        return None
    if flag in ("-C", "--workspace"):
        state["workspace"] = inline if has_inline else arguments[next_idx]
    return next_idx if has_inline else next_idx + 1


def _consume_flag(arguments, index, state):
    flag, inline, next_idx, has_inline = _parse_option(arguments, index)
    if flag in _BOOL_FLAGS and not has_inline:
        if flag in _PERM_FLAGS and not _mark_once(state, "perm"):
            return None
        return next_idx
    if flag == "--resume":
        if not _mark_once(state, "access"):
            return None
        has_arg = not has_inline and next_idx < len(arguments) and not arguments[next_idx].startswith("-")
        return next_idx + int(has_arg)
    if flag in _VALUE_FLAGS:
        return _consume_value_flag(arguments, flag, inline, next_idx, has_inline, state)
    return None


def _fast_workspace(arguments):
    """Return resolved workspace Path if args clearly qualify for background launch, else None."""
    if arguments and arguments[0] in _SUBCOMMANDS:
        return None
    state = {"workspace": None, "perm": False, "access": False}
    index = 0
    while index < len(arguments):
        index = _consume_flag(arguments, index, state)
        if index is None:
            return None
    target = Path(state["workspace"]).resolve() if state["workspace"] is not None else Path.cwd().resolve()
    return target if target.is_dir() else None


def shortcut_available():
    """Only recommend the matching sibling executable, never a namesake on PATH."""
    import filecmp
    import shutil

    invoked = os.environ.pop('MINIAGENT_LAUNCHER', '')
    release = Path(__file__).resolve().parent.parent
    if (release / '.launcher-directory').is_file():
        try:
            from . import _installer
            return _installer.repair_shortcut(release, Path(invoked) if invoked else None)
        except (ImportError, OSError, ValueError):
            return False
    source = Path(invoked)
    if source.stem.lower() != 'miniagent':
        return False
    shortcut = source.with_name('ma' + source.suffix)
    try:
        found = shutil.which('ma')
        return bool(found and not shortcut.is_symlink() and shortcut.samefile(found)
                    and filecmp.cmp(source, shortcut, shallow=False))
    except OSError:
        return False


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--version"]:
        print(f"MiniAgent {__version__}")
        return 0
    if argv is None:
        if Path(sys.argv[0]).stem.lower() in ('miniagent', 'ma'):
            os.environ['MINIAGENT_LAUNCHER'] = str(Path(sys.argv[0]).absolute())
        workspace = _fast_workspace(arguments)
        if workspace is not None:
            from . import background
            if background.can_launch_tty():
                background.configure_streams()
                return background.launch(arguments, workspace)
    from .cli import main as cli_main
    return cli_main(argv)
