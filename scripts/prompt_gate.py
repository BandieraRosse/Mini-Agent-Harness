"""Single-use local trigger. The client cannot supply model, prompts or arguments."""
import os
from pathlib import Path
import socket
import stat
import tempfile
from contextlib import contextmanager


def endpoint():
    folder = Path(tempfile.gettempdir()) / f"miniagent-ab-{os.getuid()}"
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Private benchmark directory required")
    return str(folder / "once.sock")


@contextmanager
def accept_once():
    path = endpoint()
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        try:
            listener.listen(1)
            listener.settimeout(600)
            print("Waiting for one local --collect (600s)", flush=True)
            conn, _ = listener.accept()
        finally:
            os.unlink(path)
    with conn:
        conn.settimeout(5)
        if conn.recv(1) != b"1":
            raise ValueError("Invalid trigger")
        yield conn


def collect():
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(3600)
        conn.connect(endpoint())
        conn.sendall(b"1")
        with conn.makefile("rb") as stream:
            return stream.read(2_000_000).decode("utf-8")
