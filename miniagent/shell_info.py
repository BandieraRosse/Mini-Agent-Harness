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


# Only a complete, literal Git query. A single shell call can contain several reads.
_PS_SEPARATOR = re.compile(r''' ' [^'‘’]* ' | " [^"`$“”]* " | [;'"`\#{}<>“”‘’] | \$\( | @['"] ''', re.X)
_PS_GIT_PAGE = re.compile(
    r'[ \t]*git(?:\.exe)?[ \t]+(?:grep|log|ls-files|diff|show|status)(?=[ \t|])'
    r'''(?:[\w./:*,=+@%~ \t\\-]|'[^'\r\n]*'|"[^"`$\r\n]*")*'''
    r'\|[ \t]*select(?:-object)?[ \t]+-first[ \t]+[0-9]+[ \t]*', re.I)


def _git_pages(command):
    if '-first' not in command.lower() or '--%' in command or '\n' in command or '\r' in command:
        return command
    start, parts = 0, []
    for token in _PS_SEPARATOR.finditer(command):
        if token[0] == ';':
            parts.append(command[start:token.start()])
            start = token.end()
        elif len(token[0]) == 1 or token[0][0] not in "'\"":
            return command  # Unbalanced quotes, interpolation, comments or complex script.
    parts.append(command[start:])
    return ';'.join(part + ' -Wait' if _PS_GIT_PAGE.fullmatch(part) else part for part in parts)


def prepare_commands(shell, commands, sudo=False):
    if sudo or Path(shell).stem.lower() not in ('powershell', 'pwsh'):
        return commands
    return tuple(map(_git_pages, commands))


def shell_arguments(shell: str, command: str) -> list[str]:
    if os.name != "nt":
        return [shell, "-c", command]
    if Path(shell).stem.lower() in {"pwsh", "powershell"}:
        # PowerShell 5 defaults to legacy encodings. Use a consistent UTF-8
        # boundary for its own output and for native programs attached to it.
        prefix = ("[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
                  "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                  "$OutputEncoding = [Console]::OutputEncoding; "
                  "$ErrorActionPreference = 'Stop'; $global:LASTEXITCODE = 0;\n")
        return [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                prefix + command + "\nexit $LASTEXITCODE"]
    return [shell, "/d", "/s", "/c", command]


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
        lines.append('For finite native output use Select-Object -First N -Wait (early close can fail); '
                     'use native limits or max_output_bytes.')
    return '\n'.join(lines)


def failure_hint(shell, code, output):
    if Path(shell).stem.lower() not in ('pwsh', 'powershell'):
        return None
    if code == 4294967295:
        return 'A pipeline may have closed early. Inspect effects first; use max_output_bytes or Select-Object -First N -Wait for finite output.'
    if 'CommandNotFoundException' in output:
        return 'Check Get-Command and PATH; use search_text for file searches.'
    if 'ParserError' in output or 'SyntaxError' in output:
        return 'Check PowerShell syntax and nested quotes. Avoid Bash expansions; prefer separate checks via then.'
    return None
