"""OS-owned writer locks for cooperating MiniAgent processes in a workspace."""

import errno
import os
import stat
import time

from .storage import ensure_workspace, prepare_workspace

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class LockBusyError(BlockingIOError):
    pass


def acquire_lock(workspace, name, *, check_cancelled=None):
    """Return an open lock handle. Closing it (including process exit) releases it."""
    root = prepare_workspace(workspace) if name == "workspace.lock" else ensure_workspace(workspace)
    directory = root / "locks"
    return acquire_path_lock(directory / name, check_cancelled=check_cancelled)


def acquire_path_lock(path, *, check_cancelled=None, existing=False):
    """Serialize updates to state shared by multiple MiniAgent processes."""
    if path.resolve() != path or path.is_symlink():
        raise OSError(f"Unsafe MiniAgent lock path: {path}")
    if not existing:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags if existing else flags | os.O_CREAT, 0o600)
    handle = os.fdopen(fd, "r+b", buffering=0)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Invalid MiniAgent lock file: {path}")
        while True:
            if check_cancelled is not None:
                check_cancelled()
            try:
                if os.name == "nt":
                    # Fresh descriptor at offset zero. Windows permits locking past EOF.
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if check_cancelled is None:
                    raise LockBusyError(f"Lock in use: {path.name}") from exc
                time.sleep(0.05)
    except BaseException:
        handle.close()
        raise
