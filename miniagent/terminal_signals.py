"""One display-only clock for the activity line and the terminal tab."""
import os
from time import monotonic
from typing import NamedTuple

from prompt_toolkit.utils import get_cwidth

from .activity import activity_label
from .lifecycle import ssh_terminal


_SPINNER = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
_STATIC = '◌'
_ASCII = str.maketrans(_SPINNER + _STATIC + '✓×', '|/-\\|/-\\|/*vx')


def _ascii_only(output, glyphs):
    if os.getenv('MINIAGENT_ANIMATION') == 'ascii':
        return True
    try:
        glyphs.encode(output.encoding() or 'utf-8')
    except (LookupError, UnicodeError):
        return True
    return any(get_cwidth(c) != 1 for c in glyphs)


class ActivityLine(NamedTuple):
    text: str
    marker: str = ''
    style: str = 'class:spinner'
    badge: str = ''

    def fragments(self):
        style = 'class:reconnect' if self.style == 'class:reconnect' else 'class:compact'
        return [(self.style, f' {self.marker} '), (style, self.text)]


def _idle_marker(ui, now):
    if (ui._request or {}).get('kind') in ('ask', 'choose'):
        return '?'
    if result := ui._task_result:
        success, finished = result
        if not success:
            return '×'
        if now - finished < 2:
            return '✓'
    return ''


def _title(ui, marker):
    header = ui._header
    raw = header[3] if header else ''
    # Titles may come from prompts, restored sessions or model output. Never
    # interpolate untrusted controls, bidi overrides or line breaks into OSC.
    text = ' '.join(ui._safe(raw).split())
    name = ''.join(c for c in text if c.isprintable())[:90].strip()
    return f'M{marker} {name or "MiniAgent"}'


class TerminalSignals:
    def __init__(self, ui, output):
        # The CLI installs a policy only on interactive TTYs (including a
        # worker's attached display), not on one-shot or redirected commands.
        self.output = output if ui.policy and os.getenv('MINIAGENT_TERMINAL_TITLE') != '0' else None
        self.last_title = None
        self.animate = os.getenv('MINIAGENT_ANIMATION') != '0'
        self.ascii = _ascii_only(output, _SPINNER if self.animate else _STATIC)
        self.screen = bool(os.getenv('STY')) or (os.getenv('TERM', '').startswith('screen') and not os.getenv('TMUX'))
        self.ssh = ssh_terminal()
        self.now = monotonic()

    def _spinner(self, slow=False):
        step = 3 if slow else (2 if self.ssh else 1)
        index = int(self.now * 10) // step % len(_SPINNER)
        frame = _SPINNER[index] if self.animate else _STATIC
        return frame.translate(_ASCII) if self.ascii else frame

    def activity(self, ui):
        if ui._approval is not None:
            return ActivityLine('', badge='!')
        if not ui._busy:
            return ActivityLine('', badge=_idle_marker(ui, self.now))
        if ui._stopping:
            return ActivityLine('')
        label = activity_label(ui)
        if ui._pending_queue.waiting:
            return ActivityLine(label, '?', 'class:pending.title')
        if ui.activity.reconnecting:
            return ActivityLine(label, self._spinner(slow=True) if self.animate else '!', 'class:reconnect', '~')
        tool = ui.current_tool
        if ui.activity.phase == '正在等待后台任务' or (tool and tool.name == 'poll_command'):
            return ActivityLine(label, self._spinner(slow=True), 'class:spinner.wait')
        return ActivityLine(label or '执行中', self._spinner(), 'class:spinner.tool' if tool else 'class:spinner')

    def tick(self, ui):
        self.now = monotonic()
        line = self.activity(ui)
        if self.output is not None:
            marker = line.badge or line.marker
            if self.ascii or self.screen:
                marker = marker.translate(_ASCII)
            title = _title(ui, marker)
            # GNU Screen can truncate OSC Unicode to control bytes.
            self._write(title.encode('ascii', 'replace').decode() if self.screen else title)
        return line

    def _write(self, title):
        if self.output is None or self.last_title == title:
            return
        try:
            if title is None:
                self.output.clear_title()
            else:
                self.output.set_title(title)
            self.output.flush()
            self.last_title = title
        except (OSError, ValueError, NotImplementedError):
            self.output = None  # Unsupported titles must not take down input.

    def clear(self):
        self._write(None)
