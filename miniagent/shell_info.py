"""Local capability hints, without starting a shell or changing its PATH."""
import os
from pathlib import Path
import re
import shutil


# Common literal declarations only. Skip comments and quoted examples, not a PowerShell parser.
_PS_DECLARATIONS = re.compile(
    r'''`.|<#.*?#>|#[^\n]*|'(?:''|[^'])*'|"(?:`.|[^"`])*"'''
    r'|(?:^|[;{}])[ \t]*function\s+(?:(?:global|local|script|private):)?'
    r'(rd|ri|rm|rmdir|del|erase)(?=\s*[({])', re.I | re.M | re.S)


def remove_alias_collision(shell, command):
    if Path(shell).stem.lower() not in ('powershell', 'pwsh') or 'function' not in command.lower():
        return None
    return next((m[1] for m in _PS_DECLARATIONS.finditer(command) if m[1]), None)


def shell_info(shell):
    path = Path(shell)
    name = path.stem.lower()
    version = ''
    if os.name == 'nt' and name == 'powershell':
        import winreg
        try:
            key = r'SOFTWARE\Microsoft\PowerShell\3\PowerShellEngine'
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
                value = winreg.QueryValueEx(handle, 'PowerShellVersion')[0]
            if match := re.match(r'^[0-9]+\.[0-9]+', str(value)):
                version = match[0]
        except OSError:
            pass
    elif name == 'pwsh' and re.fullmatch(r'[0-9]+(?:\.[0-9]+)*', path.parent.name):
        version = path.parent.name
    return {'shell': name, 'shell_version': version}


def shell_context(shell):
    info = shell_info(shell)
    commands = ('git', 'rg', 'python', 'python3', 'node')
    available = [name for name in commands if shutil.which(name)]
    lines = [f"Shell: {shell} {info['shell_version']}".rstrip(),
             f"On PATH (checked {'/'.join(commands)}): {', '.join(available) or 'none'}."]
    if 'rg' not in available:
        lines.append('Use search_text: internal rg detection does not put rg on PATH.')
    if info['shell'] == 'powershell':
        lines.append('Windows PowerShell: no &&, || or Bash brace expansion. Use then for separate checks.')
    if info['shell'] in ('powershell', 'pwsh'):
        lines.append('Prefer full cmdlet names. Aliases override functions: avoid r, rd, ri, rm, rmdir, del, erase as helper names.')
        lines.append('Avoid native commands piped to Select-Object -First (early close can fail); '
                     'use native limits or max_output_bytes.')
    return '\n'.join(lines)


def failure_hint(shell, code, output):
    if Path(shell).stem.lower() not in ('pwsh', 'powershell'):
        return None
    if code == 4294967295:
        return 'A pipeline may have closed early. Inspect output; prefer max_output_bytes to Select-Object -First.'
    if 'CommandNotFoundException' in output:
        return 'Check Get-Command and PATH; use search_text for file searches.'
    if 'ParserError' in output or 'SyntaxError' in output:
        return 'Check PowerShell syntax and nested quotes. Avoid Bash expansions; prefer separate checks via then.'
    return None
