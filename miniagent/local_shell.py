"""Hand the user's terminal to an interactive shell, never to a model tool."""
import asyncio
import os
import shutil
import subprocess

from .lifecycle import foreground_terminal
from .processes import shell_description


def shell_argv():
    if os.name == "nt":
        return [shell_description()]
    preferred = os.environ.get("SHELL", "")
    if os.path.isabs(preferred) and shutil.which(preferred):
        return [preferred, "-i"]
    return [shutil.which("bash") or shell_description(), "-i"]


def _run(argv, workspace):
    print("MiniAgent · 本地 Shell · 输入 exit 返回会话", flush=True)
    with subprocess.Popen(argv, cwd=workspace) as child:
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                # Ctrl+C belongs to the foreground shell, not the chat loop.
                continue


async def _handoff(argv, workspace, link):
    from prompt_toolkit.application import in_terminal

    async with in_terminal():
        # Keep the UI loop (including SSH heartbeat writes) paused until exit.
        if link:
            result = link.request("shell", argv)
            if isinstance(result, str):
                raise OSError(result)
            return result
        return _run(argv, workspace)


def shell_request(app, argument):
    ui = app.ui
    if argument:
        raise ValueError("用法：/shell（进入后再输入命令）")
    foreground = ui.attachment.foreground if ui.editor and ui.attachment else foreground_terminal()
    if ui.approval == "read-only" or not ui.tty or not foreground:
        raise ValueError("/shell 需要可写的前台交互终端。")
    argv = shell_argv()
    return argv, (f"启动交互 Shell：{argv[0]}\n目录：{app.workspace}\n"
                  "以当前用户权限运行，内部命令不逐条审批。输入 exit 返回。")


async def running_shell(app, argv):
    try:
        status = await _handoff(argv, app.workspace, app.ui.attachment)
    except (OSError, ValueError) as error:
        app.ui.error(str(error))
    else:
        app.ui.notice(f"已返回会话 · Shell 退出码 {status}")


def open_shell(app, argument):
    ui = app.ui
    argv, details = shell_request(app, argument)
    if not ui.approve("interactive_shell", details):
        return
    if ui.editor is None:
        status = _run(argv, app.workspace)
    else:
        terminal = ui.editor.app
        future = terminal.context.copy().run(
            asyncio.run_coroutine_threadsafe, _handoff(argv, app.workspace, ui.attachment), terminal.loop)
        while True:
            try:
                status = future.result()
                break
            except KeyboardInterrupt:
                if future.done():
                    raise
    ui.notice(f"已返回会话 · Shell 退出码 {status}")
