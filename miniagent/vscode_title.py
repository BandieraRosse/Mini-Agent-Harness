"""Opt the local VS Code default profile into terminal titles once, reversibly."""
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from . import config
from .lifecycle import ssh_terminal
from .locks import acquire_path_lock
from .storage import checked


_KEY = 'terminal.integrated.tabs.title'
_VALUE = '${sequence}'
_ENTRY = f'"{_KEY}": "{_VALUE}"'
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*|/\*.*?\*/', re.DOTALL)
_SKIP = ('CI', 'WSL_DISTRO_NAME', 'WSL_INTEROP', 'VSCODE_AGENT_FOLDER', 'VSCODE_PORTABLE',
         'VSCODE_REMOTE_NAME', 'REMOTE_CONTAINERS', 'CODESPACES', 'MINIAGENT_HOME')
_ERRORS = (OSError, ValueError, RuntimeError)


def _local_settings():
    if os.getenv('TERM_PROGRAM') != 'vscode' or ssh_terminal() or any(os.getenv(k) for k in _SKIP):
        return None
    if os.getenv('MINIAGENT_TERMINAL_TITLE') == '0' or os.getenv('MINIAGENT_VSCODE_TITLE') == '0':
        return None
    if 'insider' in os.getenv('TERM_PROGRAM_VERSION', '').lower():
        return None
    if sys.platform == 'win32':
        root = Path(os.getenv('APPDATA', ''))
    elif sys.platform == 'darwin':
        root = Path.home() / 'Library/Application Support'
    else:
        root = Path(os.getenv('XDG_CONFIG_HOME') or Path.home() / '.config')
    directory = root / 'Code/User'
    if not root.is_absolute() or not directory.is_dir() or (directory / 'profiles').exists():
        return None
    return checked(directory / 'settings.json')


def _invalid(*_):
    raise ValueError('Invalid VS Code settings')


def _unique(items):
    data = dict(items)
    if len(data) != len(items):
        _invalid()
    return data


def _parse(text):
    # Keep offsets in the original JSONC. Comments and trailing commas are
    # legal, but must never be confused with content inside quoted strings.
    masked = _TOKEN.sub(lambda m: m[0] if m[0][0] == '"' else ' ' * len(m[0]), text)
    clean = re.sub(r'"(?:[^"\\]|\\.)*"|(?<=[^\s{\[,])\s*,(?=\s*[}\]])',
                   lambda m: m[0] if m[0][0] == '"' else ' ' * len(m[0]), masked)
    data = json.loads(clean, object_pairs_hook=_unique, parse_constant=_invalid)
    if not isinstance(data, dict):
        _invalid()
    return data, clean.index('{') + 1


def _change(text, restore):
    data, start = _parse(text)
    tail = text[start:]
    if restore:
        if data.get(_KEY) != _VALUE or not tail.lstrip().startswith(_ENTRY):
            return None
        tail = tail.lstrip()[len(_ENTRY):].removeprefix(',')
        del data[_KEY]
    else:
        if _KEY in data:
            return None
        indent = re.search(r'\n([ \t]*)[^\s}]', tail)
        newline = '\r\n' if '\r\n' in text else '\n'
        prefix = newline + (indent[1] if indent else '    ') if '\n' in tail else ''
        tail = prefix + _ENTRY + (',' if data else '') + tail
        data[_KEY] = _VALUE
    updated = text[:start] + tail
    if _parse(updated)[0] != data:
        _invalid()
    return updated


def _read(path):
    try:
        info = checked(path).stat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024
            or not info.st_mode & stat.S_IWUSR):
        _invalid()
    return path.read_bytes()


def _replace(path, previous, content):
    fd, name = tempfile.mkstemp(dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if previous is None:
            os.link(temporary, path)  # Never clobber a concurrent first save.
        else:
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            if _read(path) != previous:
                _invalid()
            os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _apply(path, restore, automatic):
    # Record ownership, not the editor settings. After a restore or manual
    # deletion the file remains so startup won't take over the default again.
    flag = checked(config.user_directory() / 'vscode-title')
    if automatic and flag.exists():
        return False
    with acquire_path_lock(flag.with_suffix('.lock')):
        state = _read(flag)
        if state not in (None, b'managed', b'off'):
            _invalid()
        if (automatic and state is not None) or (restore and state != b'managed'):
            return False
        return _update(path, restore, flag, state)


def _update(path, restore, flag, state):
    previous = _read(path)
    raw = previous if previous is not None else b'{\n}\n'
    text = raw.decode('utf-8-sig')
    updated = _change(text, restore)
    if updated is None:
        return False
    encoded = updated.encode('utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8')
    # Never modify the editor if we cannot persist the restore/opt-out state.
    config.write_private(flag, 'off' if restore else 'managed')
    try:
        _replace(path, previous, encoded)
    except _ERRORS:
        if state is None:
            flag.unlink(missing_ok=True)
        else:
            config.write_private(flag, state.decode('ascii'))
        raise
    return True


def auto_configure(ui):
    if not ui.policy or ui.approval == 'read-only':
        return
    try:
        path = _local_settings()
        if path and _apply(path, restore=False, automatic=True):
            ui.notice('已启用 VS Code 用户级动态标题，影响所有终端。可在 /settings → 终端设置中恢复。')
    except _ERRORS:
        return  # Editor preferences must not prevent startup.


def configure(ui):
    try:
        path = _local_settings()
        if not path or ui.approval == 'read-only' or not ui.policy:
            ui.notice('请在本机 VS Code 默认配置的可写交互终端中设置。')
            return
    except _ERRORS:
        ui.notice('无法定位安全的 VS Code 用户设置文件。')
        return
    choice = ui.choose('VS Code 用户级标题 · 影响所有终端', [
        ('enable', '启用动态标题（保留已有设置）'), ('restore', '恢复默认标题（不再自动启用）')], back=True)
    if not choice:
        return
    restore = choice == 'restore'
    try:
        if _apply(path, restore, automatic=False):
            ui.notice('已恢复 VS Code 默认标题。' if restore else '已启用 VS Code 动态标题。')
        else:
            ui.notice('未更改：仅在缺少标题设置时启用，且只恢复 MiniAgent 添加的原始项。')
    except _ERRORS:
        ui.notice('未能安全更新 VS Code 用户设置，请检查文件格式、权限或并发更改。')
