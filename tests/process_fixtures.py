"""Real Python children for tests that do not exercise shell parsing."""
import os
import shlex
import sys
from unittest.mock import patch

from miniagent import processes


STARTUP_TIMEOUT = 15 if os.name == "nt" else 5
# Allow for cold cmd/PowerShell startup before measuring the behavior under test.
SHELL_STARTUP_TIMEOUT = 30 if os.name == "nt" else STARTUP_TIMEOUT


def python_commands(case):
    """Register exact commands per test, retaining ProcessManager's normal job lifecycle."""
    fixtures = {}
    shell_arguments = processes._shell_arguments

    def arguments(shell, command):
        if command in fixtures:
            return fixtures[command]
        return shell_arguments(shell, command)

    override = patch.object(processes, "_shell_arguments", arguments)
    override.start()
    case.addCleanup(override.stop)

    def register(source):
        argv = [sys.executable, "-c", source]
        command = shlex.join(argv)
        fixtures[command] = argv
        return command

    return register
