"""Worker side of the terminal. No console handles or physical terminal required."""
import asyncio
import os
import threading
from contextlib import contextmanager, suppress

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input.base import DummyInput
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output


class EventInput(DummyInput):
    def __init__(self):
        self.pending = []
        self.notify = None
        self.finished = False
        self.lock = threading.Lock()

    @property
    def closed(self):
        return self.finished

    def read_keys(self):
        with self.lock:
            keys, self.pending = self.pending, []
            return keys

    @contextmanager
    def attach(self, callback):
        loop = asyncio.get_running_loop()
        with self.lock:
            self.notify = lambda: loop.call_soon_threadsafe(callback)
            if self.pending or self.finished:
                self.notify()
        try:
            yield
        finally:
            with self.lock:
                self.notify = None

    def feed(self, batch):
        with self.lock:
            if batch is None:
                self.finished = True
            else:
                for key, data in batch:
                    if not isinstance(key, str) or not isinstance(data, str):
                        raise ValueError("无效按键")
                    self.pending.append(KeyPress(key if len(key) == 1 else Keys(key), data))
            if self.notify:
                self.notify()


class TerminalLink:
    encoding = "utf-8"

    def __init__(self, channel, display):
        self.channel = channel
        self.input = EventInput()
        self.response = threading.Event()
        self.answer = None
        size, depth, cpr = display
        self.resize(size)
        self.output = Vt100_Output(self, lambda: self.size, term=os.getenv("TERM"),
                                   default_color_depth=ColorDepth(depth), enable_cpr=cpr)

    def resize(self, size):
        rows, columns, self.foreground = size
        if type(rows) is not int or type(columns) is not int or not isinstance(self.foreground, bool):
            raise ValueError("无效终端尺寸")
        self.size = Size(max(1, min(rows, 2000)), max(1, min(columns, 4000)))

    def start(self):
        self.channel.sock.settimeout(None)
        threading.Thread(target=self._read, name="terminal-events", daemon=True).start()

    def _read(self):
        try:
            while True:
                kind, value = self.channel.receive()
                if kind == "keys":
                    self.input.feed(value)
                elif kind == "size":
                    self.resize(value)
                elif kind == "result":
                    self.answer = value
                    self.response.set()
                else:
                    return
        except (EOFError, OSError, ValueError, TypeError, RecursionError):
            pass
        finally:
            self.foreground = False
            self.response.set()
            with suppress(RuntimeError):
                self.input.feed(None)

    def request(self, kind, value):
        self.answer = None
        self.response.clear()
        self.channel.send(kind, value)
        while not self.response.wait(.2):
            if self.input.closed:
                raise EOFError
        if self.answer is None:
            raise EOFError
        return self.answer

    def isatty(self):
        return True

    def write(self, text):
        with suppress(OSError):
            for offset in range(0, len(text), 524288):
                self.channel.send("draw", text[offset:offset + 524288])
        return len(text)

    def flush(self):
        pass

    def detach(self, identifier):
        with suppress(OSError):
            self.channel.send("background", [os.getpid(), identifier])
        self.close()

    def finish(self, status):
        with suppress(OSError):
            self.channel.send("exit", status)
        self.close()

    def close(self):
        self.channel.close()
