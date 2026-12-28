"""Bounded local previews of Git changes; never part of the model transcript."""
import os
from pathlib import Path
import shutil
import subprocess
import threading

from .panels import Panel
from .security import protected_path


_PREVIEW = 32000
_DIFF = ('diff', '--relative', '--no-color', '--no-ext-diff', '--no-textconv', '--no-renames',
         '--ignore-submodules=all')


def _git(root, *args, limit=1024 * 1024):
    git = shutil.which('git')
    if not git or not Path(git).is_absolute():
        raise ValueError('未在系统 PATH 找到 Git。')
    argv = [git, '--no-pager', '--no-optional-locks', '--literal-pathspecs', '-c', 'core.fsmonitor=false', *args]
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_NO_LAZY_FETCH='1')
    with subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        timer = threading.Timer(10, proc.kill)
        timer.start()
        try:
            data = proc.stdout.read(limit + 1)
            if len(data) > limit:
                proc.kill()
            elif proc.wait():
                raise ValueError('Git 读取失败，请确认当前工作区是可用的 Git 仓库且读取未超时。')
            return data
        finally:
            timer.cancel()


def _records(root, *args):
    raw = _git(root, *args, '--', '.')
    if len(raw) > 1024 * 1024:
        raise ValueError('改动列表过大，请在更小的工作目录查看。')
    return raw.split(b'\0')[:-1]


def _changes(root):
    for stage, extra in (('未暂存', ()), ('已暂存', ('--cached',))):
        for row in _records(root, *_DIFF, *extra, '--numstat', '-z'):
            plus, minus, path = row.split(b'\t', 2)
            count = '二进制' if plus == b'-' else f'+{plus.decode()} -{minus.decode()}'
            yield stage, os.fsdecode(path), count
    for path in _records(root, 'ls-files', '--others', '--exclude-standard', '-z'):
        yield '未跟踪', os.fsdecode(path), '新增'


def _safe_path(root, name):
    path = root / name
    if (not name or not path.is_relative_to(root) or '..' in Path(name).parts
            or protected_path(path.parts) or path.resolve() != path):
        raise ValueError('受保护的路径或符号链接，不显示内容。')
    return path


def _preview(app, item):
    stage, name = item
    path = _safe_path(app.workspace, name)
    app.agent.tools._path(str(path), read_only=True)
    if stage == '未跟踪':
        if not path.is_file():
            raise ValueError('文件已移除或不是普通文件。')
        with path.open('rb') as stream:
            raw = stream.read(_PREVIEW + 1)
    else:
        extra = ('--cached',) if stage == '已暂存' else ()
        raw = _git(app.workspace, *_DIFF, *extra, '--', name, limit=_PREVIEW)
    panel = Panel(app.ui._safe(f'{stage} · {name}'), app.ui._safe)
    if b'\0' in raw:
        panel.print('二进制文件，不显示内容。')
    else:
        panel.print(raw[:_PREVIEW].decode('utf-8', 'replace') or '文件为空或差异已消失。')
        if len(raw) > _PREVIEW:
            panel.notice('… 预览已截断')
    return panel


def _options(app):
    rows = []
    for stage, name, count in _changes(app.workspace):
        if protected_path(Path(name).parts):
            continue
        label = app.ui._safe(f'{stage}  {count}  {name}').replace('\n', '↵')
        rows.append(((stage, name), label))
    return rows


def show(app, argument, *, running=False):
    if argument:
        raise ValueError('用法：/diff')
    title = '工作区全部改动 · 含其他会话及手动修改'
    options = _options(app)
    if running:
        from .running_commands import choose, panel_request
        return choose(title, options or [(None, '没有可显示的改动')],
                      lambda item: lambda: panel_request(_preview(app, item)))
    if not options:
        app.ui.notice('工作区没有可显示的改动。')
        return
    item = app.ui.choose(title, options)
    if item:
        panel = _preview(app, item)
        if app.ui.editor:
            app.ui.show_panel(panel)
        else:
            app.ui.print(panel.text())
