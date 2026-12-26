"""Physical console adapter owned by the foreground launcher."""
import asyncio
from contextlib import closing, suppress

from prompt_toolkit.input import create_input
from prompt_toolkit.output import create_output

from . import local_shell
from .lifecycle import foreground_terminal, ssh_terminal, ssh_keys
from .terminal_channel import connect


class Console:
    def __init__(self, workspace):
        self.workspace = workspace
        self.input = create_input()
        self.output = create_output()
        self.channel = None
        self.timer = None
        self.size = None
        if ssh_terminal():
            ssh_keys()

    def dimensions(self):
        size = self.output.get_size()
        return [size.rows, size.columns, foreground_terminal()]

    def display(self):
        self.size = self.dimensions()
        return [self.size, self.output.get_default_color_depth().value, self.output.responds_to_cpr]

    def read(self, flush=False):
        try:
            if self.timer:
                self.timer.cancel()
            keys = self.input.flush_keys() if flush else self.input.read_keys()
            if self.input.closed:
                raise EOFError
            if keys:
                self.channel.send("keys", [(key.key, key.data) for key in keys])
            if not flush:
                delay = 0.5 if ssh_terminal() else 0.05
                self.timer = asyncio.get_running_loop().call_later(delay, self.read, True)
        except (OSError, EOFError, ValueError):
            self.channel.close()

    async def resize(self):
        try:
            while True:
                await asyncio.sleep(.1)
                size = self.dimensions()
                if size != self.size:
                    self.channel.send("size", size)
                    self.size = size
        except (OSError, ValueError):
            self.channel.close()

    def shell(self, argv):
        if argv != local_shell.shell_argv() or not foreground_terminal():
            return "当前终端不允许启动该 Shell。"
        with self.input.detach(), self.input.cooked_mode():
            try:
                return local_shell._run(argv, self.workspace)
            except OSError as error:
                return str(error)

    def switch(self, request):
        address, mode = request
        try:
            peer = connect(address)
            try:
                peer.send("resume", [mode, self.display()])
                if peer.receive() != ["ready", None]:
                    raise ValueError("无法接回")
                peer.sock.settimeout(None)
            except BaseException:
                peer.close()
                raise
        except (OSError, EOFError, TypeError, ValueError, RecursionError):
            self.channel.send("result", False)
            return
        old, self.channel = self.channel, peer
        with closing(old), suppress(OSError):
            old.send("result", True)

    def sudo(self):
        from .sudo import password_terminal

        if not foreground_terminal():
            self.channel.send("result", False)
            return
        with self.input.detach(), self.input.cooked_mode(), password_terminal() as path:
            self.channel.send("result", path)
            if self.channel.receive() != ["sudo_done", None]:
                raise ValueError("sudo 终端交接失败")
        self.channel.send("result", True)

    async def events(self):
        while True:
            kind, data = await asyncio.to_thread(self.channel.receive)
            if kind == "draw":
                self.output.write_raw(data)
                self.output.flush()
            elif kind == "shell":
                self.channel.send("result", self.shell(data))
            elif kind == "sudo":
                self.sudo()
            elif kind == "switch":
                self.switch(data)
            elif kind == "background":
                return data
            elif kind == "exit":
                return data
            else:
                raise ValueError("未知终端消息")

    async def run(self, channel):
        self.channel = channel
        try:
            channel.send("display", self.display())
            channel.sock.settimeout(None)
            with self.input.raw_mode(), self.input.attach(self.read):
                polling = asyncio.create_task(self.resize())
                try:
                    return await self.events()
                finally:
                    polling.cancel()
                    if self.timer:
                        self.timer.cancel()
        finally:
            self.channel.close()
            self.input.close()

    def serve(self, channel):
        try:
            result = asyncio.run(self.run(channel))
        except (OSError, EOFError, KeyboardInterrupt, ValueError):
            with suppress(OSError):
                self.output.disable_mouse_support()
                self.output.disable_bracketed_paste()
                self.output.quit_alternate_screen()
                self.output.show_cursor()
                self.output.flush()
                print("终端连接已断开。")
            return 1
        if isinstance(result, list):
            pid, identifier = result
            print(f"任务已转入后台（PID {pid}）。用 miniagent --resume {identifier} 恢复。"
                  "需要新审批的操作将被拒绝。", flush=True)
            return 0
        return result
