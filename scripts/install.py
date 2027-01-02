#!/usr/bin/env python3
"""Install a portable MiniAgent release using only the Python standard library."""

import argparse
import compileall
import hashlib
from collections import deque
from http.client import HTTPException, IncompleteRead
import json
import math
import ntpath
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import socket
import ssl
import sys
import tarfile
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener, urlopen


MAX_DOWNLOAD = 32 * 1024 * 1024
MAX_UNPACKED = 128 * 1024 * 1024
LAUNCHER_MARKER = "# MiniAgent managed launcher"
PATH_MARKER = "# MiniAgent command"
WINDOWS = os.name == "nt"


def default_prefix():
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "MiniAgent"
    return Path.home() / ".local/share/miniagent"


def launcher_text(release):
    if WINDOWS:
        # UTF-8 also supports non-ASCII user/project paths. Disable delayed
        # expansion so exclamation marks in paths and arguments survive.
        paths = [sys.executable, str(release / "agent.py")]
        if any(any(char in path for char in '\"\r\n') for path in paths):
            raise ValueError("Unsupported quote or newline in launcher path")
        python, entry = (path.replace("%", "%%") for path in paths)
        return ("@echo off\nsetlocal DisableDelayedExpansion\n"
                "rem " + LAUNCHER_MARKER + "\n"
                'for /f "tokens=2 delims=:" %%G in (\'chcp\') do set "miniagent_cp=%%G"\n'
                'chcp 65001 >nul\n'
                'set "MINIAGENT_LAUNCHER=%~f0"\n'
                f'"{python}" "{entry}" %*\n'
                'set "miniagent_exit=%errorlevel%"\n'
                'chcp %miniagent_cp% >nul\nexit /b %miniagent_exit%\n')
    shell = shutil.which("sh") or "/bin/sh"
    if any(char.isspace() for char in shell):
        raise ValueError("Unsupported whitespace in launcher shell path")
    return ("#!" + shell + "\n" + LAUNCHER_MARKER + '\nexport MINIAGENT_LAUNCHER="$0"\nexec ' + shlex.quote(sys.executable)
            + " " + shlex.quote(str(release / "agent.py")) + ' "$@"\n')


def path_command(bin_dir):
    directory = str(Path(bin_dir).expanduser().resolve())
    if WINDOWS:
        return "$env:Path = '" + directory.replace("'", "''") + ";' + $env:Path"
    return "export PATH=" + shlex.quote(directory) + ':"$PATH"'


def on_path(directory):
    """Whether this process already resolves commands from the directory."""
    target = normalize_entry(directory)
    return any(normalize_entry(part) == target
               for part in os.environ.get("PATH", "").split(os.pathsep) if part)


def normalize_entry(value):
    """Compare PATH entries regardless of quoting, trailing separators, links or Windows case."""
    text = str(value)
    if WINDOWS:
        return ntpath.normcase(ntpath.normpath(os.path.expandvars(text)))
    return os.path.realpath(text)


def shell_path_entries(text, home):
    """Directories that PATH assignments in existing shell startup text already provide."""
    entries = set()
    for line in text.splitlines():
        match = re.match(r"\s*(?:export\s+)?PATH=(.*)$", line)
        if not match:
            continue
        for token in match.group(1).split(":"):
            entry = shell_entry(token, home)
            if entry:
                entries.add(entry)
    return entries


def shell_entry(token, home):
    """Normalize one PATH token; ignore expansions the installer cannot resolve reliably."""
    value = token.strip().strip("\"'")
    for prefix in ("~", "$HOME", "${HOME}"):
        if value == prefix or value.startswith(prefix + "/"):
            value = str(home) + value[len(prefix):]
            break
    if not os.path.isabs(value) or "$" in value or "`" in value:
        return None
    return normalize_entry(value)


def path_block(directory):
    """Guarded PATH line: sourcing several startup files never repeats one directory."""
    literal = directory.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return (PATH_MARKER + '\ncase ":$PATH:" in *:"' + literal + '":*) ;; *) export PATH="'
            + literal + ':$PATH" ;; esac')


def notify_environment_change():
    """Tell desktop applications to refresh the persisted user environment."""
    import ctypes
    from ctypes import wintypes

    send = ctypes.windll.user32.SendMessageTimeoutW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR,
                     wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    send.restype = wintypes.LPARAM
    result = ctypes.c_size_t()
    send(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result))


def base_url(value):
    parts = urlsplit(value)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment
            or any(char.isspace() for char in value)):
        raise ValueError("Use an HTTP(S) distribution URL without credentials or query parameters")
    return value.rstrip("/")


def _size(n):
    for unit in ("B", "KiB", "MiB"):
        if n < 1024 or unit == "MiB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _progress(count, total, speed, elapsed, width):
    rate = f"{_size(speed)}/s"
    if not total:
        return f"{_size(count)}  {rate}  {elapsed:.0f}s"
    ratio = min(count / total, 1)
    eta = f"  ETA {math.ceil((total - count) / speed)}s" if speed and count < total else ""
    line = f"{int(ratio * 100):3}%  {_size(count)}/{_size(total)}  {rate}{eta}"
    bars = min(20, width - len(line) - 3)
    if bars < 5:
        return line if len(line) <= width else f"{int(ratio * 100)}%  {rate}"
    return "[" + ("#" * int(bars * ratio)).ljust(bars, "-") + "] " + line


def _network_error(error, connecting):
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}", error.code in (408, 429, 500, 502, 503, 504)
    if isinstance(error, URLError):
        error = error.reason
    if isinstance(error, ssl.SSLCertVerificationError):
        return "TLS certificate verification failed", False
    if isinstance(error, socket.gaierror):
        return "DNS lookup failed", error.errno == socket.EAI_AGAIN
    if isinstance(error, TimeoutError):
        return ("Connection timed out" if connecting else "No data for 15s"), True
    if isinstance(error, ConnectionRefusedError):
        return "Connection refused", True
    if isinstance(error, (ConnectionError, IncompleteRead)):
        return "Connection interrupted", True
    return "Network request failed", False


class _Transfer:
    """Report progress even while DNS, response headers or body reads block."""

    def __init__(self):
        self.done = threading.Event()
        self.state = (time.monotonic(), 0, None)
        self.data = bytearray()
        self.error = None

    def receive(self, url, limit, direct, expected):
        try:
            open_url = build_opener(ProxyHandler({})).open if direct else urlopen
            with open_url(url, timeout=15) as response:
                if urlsplit(url).scheme == "https" and urlsplit(response.geturl()).scheme != "https":
                    raise ValueError("Download redirected away from HTTPS")
                length = response.getheader("Content-Length", "")
                total = expected or (int(length) if length.isdecimal() else 0)
                self.state = (time.monotonic(), 0, total)
                while not self.done.is_set():
                    chunk = response.read1(min(65536, limit + 1 - len(self.data)))
                    if not chunk:
                        if len(self.data) < total:
                            raise ConnectionError()
                        return
                    self.data.extend(chunk)
                    if len(self.data) > limit:
                        raise ValueError("Download exceeds the size limit")
                    self.state = (time.monotonic(), len(self.data), total)
        except Exception as error:
            self.error = error
            # urlopen raises HTTPError before the response context is entered.
            if isinstance(error, HTTPError):
                error.close()
        finally:
            self.done.set()

    def wait(self, deadline, quiet, on_progress=None, cancel_event=None):
        start = time.monotonic()
        samples = deque([(start, 0)])
        verbose = not quiet and on_progress is None
        tty = verbose and sys.stderr.isatty()
        interval = 0.1 if (on_progress is not None or cancel_event is not None) else 0.2
        warned = False
        try:
            while not self.done.wait(min(interval, max(0, deadline - time.monotonic()))):
                if cancel_event is not None and cancel_event.is_set():
                    raise KeyboardInterrupt()
                now = time.monotonic()
                last, count, total = self.state
                idle = now - last
                if now >= deadline or idle >= (10 if total is None else 15):
                    raise TimeoutError()
                if quiet and on_progress is None:
                    continue
                if tty or on_progress is not None:
                    samples.append((now, count))
                    while len(samples) > 1 and samples[1][0] <= now - 2:
                        samples.popleft()
                    speed = (count - samples[0][1]) / max(0.001, now - samples[0][0])
                if on_progress is not None:
                    eta = math.ceil((total - count) / speed) if total and speed > 0 and count < total else None
                    on_progress({
                        "stage": "connecting" if total is None else "downloading",
                        "downloaded": count,
                        "total": total or 0,
                        "speed": speed,
                        "elapsed": now - start,
                        "idle": idle,
                        "stalled": idle >= 3,
                        "eta": eta,
                    })
                    continue
                if idle >= 3 and not warned and not tty:
                    print("Waiting for server (no data for 3s)...", file=sys.stderr, flush=True)
                warned = idle >= 3
                if tty:
                    width = max(1, shutil.get_terminal_size().columns - 1)
                    line = _progress(count, total, speed, now - start, width)
                    if warned:
                        line = f"No data for {int(idle)}s  " + line
                    print("\r" + line[:width].ljust(width), end="", file=sys.stderr, flush=True)
            if cancel_event is not None and cancel_event.is_set():
                raise KeyboardInterrupt()
            if self.error is not None:
                raise self.error
            data = bytes(self.data)
            if on_progress is not None:
                elapsed = max(0.001, time.monotonic() - start)
                on_progress({
                    "stage": "downloaded",
                    "downloaded": len(data),
                    "total": self.state[2] or len(data),
                    "speed": len(data) / elapsed,
                    "elapsed": elapsed,
                    "idle": 0.0,
                    "stalled": False,
                    "eta": 0,
                })
            return data
        except (OSError, HTTPException) as error:
            message, retry = _network_error(error, self.state[2] is None)
            raise (ConnectionError if retry else OSError)(message) from None
        finally:
            self.done.set()
            if tty and len(samples) > 1:
                print(file=sys.stderr)


def _wait_retry(delay, attempt, error, host, route, on_progress, cancel_event):
    if on_progress is None and cancel_event is None:
        time.sleep(delay)
        return
    until = time.monotonic() + delay
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt()
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        if on_progress is not None:
            on_progress({
                "stage": "retrying",
                "error": str(error),
                "attempt": attempt + 1,
                "max_attempts": 2,
                "retry_in": remaining,
                "host": host,
                "route": route,
            })
        step = min(0.1, remaining)
        if cancel_event is not None:
            if cancel_event.wait(step):
                raise KeyboardInterrupt()
        else:
            time.sleep(step)


def download(url, limit, *, timeout=120, direct=False, expected=None, quiet=False,
             on_progress=None, cancel_event=None):
    deadline = time.monotonic() + timeout
    host = urlsplit(url).netloc.rsplit("@", 1)[-1]
    route = "direct" if direct else "system proxy settings"
    verbose = not quiet and on_progress is None
    for attempt, delay in enumerate((1, 3, 0)):
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt()
        start = time.monotonic()
        if start >= deadline:
            raise TimeoutError(f"Download timed out after {timeout}s")
        if verbose:
            print(f"Connecting to {host} ({route})...", file=sys.stderr, flush=True)
        elif on_progress is not None:
            on_progress({
                "stage": "connecting",
                "host": host,
                "route": route,
                "attempt": attempt + 1,
                "max_attempts": 3,
                "downloaded": 0,
                "total": expected or 0,
                "speed": 0.0,
                "elapsed": 0.0,
                "idle": 0.0,
                "stalled": False,
                "eta": None,
            })
        try:
            transfer = _Transfer()
            threading.Thread(target=transfer.receive, args=(url, limit, direct, expected), daemon=True).start()
            data = transfer.wait(deadline, quiet, on_progress=on_progress, cancel_event=cancel_event)
        except ConnectionError as error:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Download timed out after {timeout}s") from None
            if quiet or not delay or time.monotonic() + delay >= deadline:
                raise OSError(f"{error}. Check network, proxy and server.") from None
            if verbose:
                print(f"{error}. Retrying in {delay}s ({attempt + 1}/2)...", file=sys.stderr, flush=True)
            _wait_retry(delay, attempt, error, host, route, on_progress, cancel_event)
            continue
        elapsed = max(0.001, time.monotonic() - start)
        if verbose:
            print(f"Downloaded {_size(len(data))} in {elapsed:.2f}s ({_size(len(data)/elapsed)}/s)",
                  file=sys.stderr, flush=True)
        return data


def release_manifest(content):
    data = json.loads(content)
    version = data.get("version", "") if isinstance(data, dict) else ""
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", version):
        raise ValueError("Invalid release version")
    if data.get("filename") != f"miniagent-{version}.tar.gz":
        raise ValueError("Invalid release filename")
    if not isinstance(data.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", data["sha256"]):
        raise ValueError("Invalid release checksum")
    if type(data.get("size")) is not int or not 0 < data["size"] <= MAX_DOWNLOAD:
        raise ValueError("Invalid release size")
    minimum = data.get("python_min", "")
    if not isinstance(minimum, str) or not re.fullmatch(r"3\.\d+", minimum):
        raise ValueError("Invalid Python requirement")
    if sys.version_info[:2] < tuple(map(int, minimum.split("."))):
        raise ValueError(f"This release needs Python {minimum} or newer")
    return data


def unpack(archive, destination, version, *, cancel_event=None):
    """Extract regular files only, with one known top-level directory."""
    top = f"miniagent-{version}"
    total, seen = 0, set()
    with tarfile.open(archive, "r:gz") as handle:
        for member in handle:
            if cancel_event is not None and cancel_event.is_set():
                raise KeyboardInterrupt()
            path = PurePosixPath(member.name)
            if (not path.parts or path.parts[0] != top or path.is_absolute()
                    or ".." in path.parts or "\\" in member.name or ":" in member.name
                    or not (member.isfile() or member.isdir())
                    or member.name in seen or len(seen) >= 10_000):
                raise ValueError("Unsafe or invalid release archive")
            seen.add(member.name)
            total += member.size
            if member.size < 0 or total > MAX_UNPACKED:
                raise ValueError("Unpacked release exceeds the size limit")
            target = destination.joinpath(*path.parts)
            target.resolve().relative_to(destination.resolve())
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with handle.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o644)
    root = destination / top
    if not (root / "agent.py").is_file() or not (root / "miniagent" / "__init__.py").is_file():
        raise ValueError("Release is missing the MiniAgent entry point")
    return root


def existing_release(release, digest):
    if not release.exists() and not release.is_symlink():
        return False
    marker = release / ".release-sha256"
    package = release / "miniagent"
    files = (marker, release / "agent.py", package / "__init__.py")
    if (release.is_symlink() or not release.is_dir() or package.is_symlink()
            or any(path.is_symlink() or not path.is_file() for path in files)
            or (release / ".launcher-directory").is_symlink()
            or marker.stat().st_size != len(digest) or marker.read_bytes() != digest.encode("ascii")):
        raise ValueError("Existing release directory is not a verified MiniAgent installation")
    return True


def _precompile(release):
    """Best-effort bytecode compilation so the first run after an update starts warm."""
    try:
        compileall.compile_dir(release, quiet=2)
    except Exception:
        pass


def managed_launcher(path):
    if path.is_symlink() or not path.is_file():
        return False
    with path.open('rb') as handle:
        marker = ('rem ' if WINDOWS else '') + LAUNCHER_MARKER
        return marker.encode() in handle.read(512).splitlines()


def write_launcher(launcher, text):
    fd, name = tempfile.mkstemp(prefix='.miniagent-', dir=launcher.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\r\n' if WINDOWS else '\n') as handle:
            handle.write(text)
        os.chmod(name, 0o755)
        os.replace(name, launcher)
    finally:
        Path(name).unlink(missing_ok=True)


def install_shortcut(bin_dir, text, *, quiet=False):
    shortcut = bin_dir / ('ma.cmd' if WINDOWS else 'ma')
    try:
        if shortcut.exists() or shortcut.is_symlink():
            if not managed_launcher(shortcut):
                if not quiet:
                    print(f'Skipping ma: existing command at {shortcut}', file=sys.stderr)
                return False
            if shortcut.read_bytes() == text.replace('\n', '\r\n' if WINDOWS else '\n').encode():
                return True
        else:
            conflict = shutil.which('ma')
            if conflict:
                if not quiet:
                    print(f'Skipping ma: command already on PATH: {conflict}', file=sys.stderr)
                return False
        write_launcher(shortcut, text)
        return True
    except OSError as exc:
        if not quiet:
            print(f'Skipping ma: {exc}', file=sys.stderr)
        return False


def repair_shortcut(release, source):
    """Only repair the active release, including launchers from pre-ma updaters."""
    digest = (release / '.release-sha256').read_text(encoding='ascii')
    if not re.fullmatch('[0-9a-f]{64}', digest) or not existing_release(release, digest):
        return False
    directory = Path((release / '.launcher-directory').read_text(encoding='utf-8'))
    primary = directory / ('miniagent.cmd' if WINDOWS else 'miniagent')
    if not directory.is_absolute() or not managed_launcher(primary):
        return False
    text = launcher_text(release)
    legacy = text.replace('set "MINIAGENT_LAUNCHER=%~f0"\n', '').replace('export MINIAGENT_LAUNCHER="$0"\n', '')
    current = primary.read_text(encoding='utf-8')
    if current not in (text, legacy) or not install_shortcut(directory, text, quiet=True):
        return False
    shortcut = directory / ('ma.cmd' if WINDOWS else 'ma')
    found = shutil.which('ma')
    return bool(found and shortcut.samefile(found) and (source == primary or (not source and current == legacy)))


def install(url, prefix, bin_dir, *, expected=None, direct=False, on_progress=None, cancel_event=None):
    def report(stage, **fields):
        if on_progress is not None:
            on_progress({"stage": stage, **fields})

    def check_cancelled():
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt()

    url = base_url(url)
    host = urlsplit(url).netloc.rsplit("@", 1)[-1]
    route = "direct" if direct else "system proxy settings"
    prefix, bin_dir = Path(prefix).expanduser().resolve(), Path(bin_dir).expanduser().resolve()
    launcher = bin_dir / ("miniagent.cmd" if WINDOWS else "miniagent")
    if (launcher.exists() or launcher.is_symlink()) and not managed_launcher(launcher):
        raise ValueError(f"Existing command is not managed by MiniAgent: {launcher}")

    check_cancelled()
    report("manifest", host=host, route=route)
    manifest_progress = (lambda event: report(
        "retrying" if event.get("stage") == "retrying" else "manifest",
        host=host, route=route,
        **{k: v for k, v in event.items() if k not in {"stage", "downloaded", "total", "speed", "eta", "host", "route"}},
    )) if on_progress is not None else None
    manifest_options = {}
    if manifest_progress is not None:
        manifest_options["on_progress"] = manifest_progress
    if cancel_event is not None:
        manifest_options["cancel_event"] = cancel_event
    manifest = release_manifest(download(url + '/manifest.json', 16_384, direct=direct, **manifest_options))
    if expected is not None and manifest != expected:
        raise ValueError('Release changed after confirmation. Restart to check again.')
    releases = prefix / "releases"
    if releases.is_symlink():
        raise ValueError("Release storage must not be a symbolic link")
    releases.resolve().relative_to(prefix)
    release = releases / (manifest["version"] + "-" + manifest["sha256"][:16])
    reused = existing_release(release, manifest["sha256"])
    downloaded = 0
    if not reused:
        if on_progress is None:
            print(f"Downloading {manifest['filename']}...", file=sys.stderr, flush=True)
        else:
            report("connecting", filename=manifest["filename"], total=manifest["size"],
                   sha256=manifest["sha256"], host=host, route=route)
        archive_options = {}
        if on_progress is not None:
            archive_options["on_progress"] = on_progress
        if cancel_event is not None:
            archive_options["cancel_event"] = cancel_event
        archive = download(url + '/' + manifest['filename'], manifest['size'],
                           direct=direct, expected=manifest['size'], **archive_options)
        downloaded = len(archive)
        report("verifying", downloaded=downloaded, total=manifest["size"],
               sha256=manifest["sha256"], filename=manifest["filename"])
        if len(archive) != manifest["size"] or hashlib.sha256(archive).hexdigest() != manifest["sha256"]:
            raise ValueError("Release checksum/size mismatch; existing installation was kept")
        if on_progress is None:
            print("SHA-256 verified. Installing...", file=sys.stderr, flush=True)
        report("extracting", downloaded=downloaded, total=manifest["size"],
               sha256=manifest["sha256"], verified=True)
        releases.mkdir(parents=True, exist_ok=True)
        # Staging and cleanup stay within the explicit installation directory.
        with tempfile.TemporaryDirectory(prefix=".install-", dir=prefix) as temporary:
            staging = Path(temporary).resolve()
            staging.relative_to(prefix)
            bundle = staging / "release.tar.gz"
            bundle.write_bytes(archive)
            extracted = unpack(bundle, staging, manifest["version"], cancel_event=cancel_event)
            if not existing_release(release, manifest["sha256"]):
                check_cancelled()
                (extracted / ".release-sha256").write_text(manifest["sha256"], encoding="ascii")
                extracted.rename(release)
                report("precompiling", downloaded=downloaded, total=manifest["size"],
                       sha256=manifest["sha256"], verified=True)
                _precompile(release)
    check_cancelled()
    report("installing", reused=reused, version=manifest["version"],
           downloaded=downloaded, total=manifest["size"], sha256=manifest["sha256"], verified=True)
    (release / '.launcher-directory').write_text(str(bin_dir), encoding='utf-8')
    bin_dir.mkdir(parents=True, exist_ok=True)
    text = launcher_text(release)
    write_launcher(launcher, text)
    install_shortcut(bin_dir, text)
    report("done", reused=reused, version=manifest["version"],
           downloaded=downloaded, total=manifest["size"], sha256=manifest["sha256"], verified=True)
    return manifest, launcher


def add_to_path(bin_dir):
    """Configure user PATH once; repeated runs, shells and legacy lines add nothing."""
    if WINDOWS:
        return windows_add_to_path(bin_dir)
    directory = str(Path(bin_dir).expanduser().resolve())
    home = Path.home()
    for path in startup_files(home):
        append_path_block(path, directory, home)
    return path_command(bin_dir)


def windows_add_to_path(bin_dir):
    import winreg

    directory = str(Path(bin_dir).expanduser().resolve())
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0,
                            winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
            raise ValueError("User PATH is not a string")
        if normalize_entry(directory) not in {normalize_entry(part) for part in value.split(";") if part}:
            winreg.SetValueEx(key, "Path", 0, kind,
                              value + (";" if value and not value.endswith(";") else "") + directory)
    notify_environment_change()
    return path_command(bin_dir)


def startup_files(home):
    """Startup files read by login shells and by the interactive shell running the installer."""
    shell = Path(os.environ.get("SHELL", "sh")).name
    files = [home / ".profile"]
    if shell in {"bash", "zsh"}:
        files.append(home / (".bashrc" if shell == "bash" else ".zshrc"))
    return files


def append_path_block(path, directory, home):
    """Append the guarded block unless this file already provides the directory."""
    import fcntl

    target = normalize_entry(directory)
    block = path_block(directory)
    with path.open("a+", encoding="utf-8") as handle:
        # Parallel installs serialize here, so the check below cannot add a second block.
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        handle.seek(0)
        content = handle.read()
        if block in content or target in shell_path_entries(content, home):
            return
        handle.write(("\n" if content else "") + block + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Distribution service URL, e.g. http://server:8765")
    parser.add_argument("--prefix", type=Path, default=default_prefix())
    parser.add_argument("--bin-dir", type=Path, default=default_prefix() / "bin" if WINDOWS else Path.home() / ".local/bin")
    parser.add_argument("--add-to-path", action="store_true", help="Add the command directory to user PATH or shell startup files")
    args = parser.parse_args(argv)
    if sys.version_info < (3, 10):
        parser.exit(1, "MiniAgent requires Python 3.10 or newer\n")
    try:
        manifest, launcher = install(args.url, args.prefix, args.bin_dir)
    except KeyboardInterrupt:
        parser.exit(130, "\nInstallation cancelled.\n")
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"Install failed: {error}\n")
    print(f"Installed MiniAgent {manifest['version']}: {launcher}")
    if args.add_to_path:
        try:
            line = add_to_path(args.bin_dir)
            print("User PATH configured. For this shell, run:\n  " + line)
        except (OSError, ValueError):
            print("Installed successfully; PATH could not be configured. Run:\n  " + path_command(launcher.parent))
    elif not on_path(launcher.parent):
        print("Add the command to this shell:\n  " + path_command(launcher.parent))
    print("Run: miniagent -C " + (r"C:\path\to\project" if WINDOWS else "/path/to/project")
          + "\nThe API key is requested privately on first start.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
