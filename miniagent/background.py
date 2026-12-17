"""Keep the original agent process alive when its terminal is dismissed."""

import os
from pathlib import Path
import subprocess
import sys


def _inherit(writer):
    if os.name != 'nt':
        return writer, dict(pass_fds=(writer,))
    import msvcrt
    handle = msvcrt.get_osfhandle(writer)
    os.set_handle_inheritable(handle, True)
    startup = subprocess.STARTUPINFO()
    startup.lpAttributeList = {'handle_list': [handle]}
    return handle, dict(startupinfo=startup)


def can_launch(args):
    return not (args.plain or args.no_save or args.task or args.prompt or args.list_workspaces
                or args.list_sessions or args.list_skills) and sys.stdin.isatty() and sys.stdout.isatty()


def launch(arguments):
    """The shell waits for this launcher until the worker exits or releases it."""
    reader, writer = os.pipe()
    with os.fdopen(reader, 'rb') as channel:
        try:
            token, options = _inherit(writer)
            root = str(Path(__file__).resolve().parent.parent)
            # Replace the implicit -c working directory with the launcher's package root.
            code = ("import sys; sys.path[:int(sys.path[:1] == [''])] = [sys.argv.pop(1)]; "
                    "from miniagent.background import worker; "
                    f"raise SystemExit(worker({token}))")
            process = subprocess.Popen([sys.executable, '-c', code, root, *arguments], **options)
        finally:
            os.close(writer)
        while True:
            try:
                if channel.read(1):
                    return 0
                return process.wait()
            except KeyboardInterrupt:
                # The worker receives the same foreground signal and restores the tty.
                continue


def worker(token):
    from .cli import main
    if os.name == 'nt':
        import msvcrt
        token = msvcrt.open_osfhandle(token, os.O_WRONLY | os.O_BINARY)
    os.set_inheritable(token, False)
    with os.fdopen(token, 'wb', buffering=0) as channel:
        return main(sys.argv[1:], release=lambda identifier: detach(channel, identifier))


def detach(channel, identifier):
    """Called after prompt-toolkit has restored the tty. Never restart the task."""
    if os.name != 'nt':
        os.setsid()
    print(f'任务已转入后台（PID {os.getpid()}）。完成后用 miniagent --resume {identifier} 查看。'
          '需要新审批的操作将被拒绝。', flush=True)
    with open(os.devnull, 'r+b') as null:
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
    if os.name == 'nt':
        import ctypes
        ctypes.windll.kernel32.FreeConsole()
    channel.write(b'1')
