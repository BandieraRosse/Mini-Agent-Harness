"""Decode Windows and VT mouse packets without changing terminal selection state."""
from prompt_toolkit.keys import Keys
from prompt_toolkit.mouse_events import MouseEventType


def wheel_direction(key, data):
    direction = None
    if key == Keys.WindowsMouseEvent:
        event_type = data.split(';')[1]
        if event_type == MouseEventType.SCROLL_UP.value:
            direction = -3
        elif event_type == MouseEventType.SCROLL_DOWN.value:
            direction = 3
    else:
        # Wheel buttons 64/65, with Shift/Alt/Ctrl bits removed. Support
        # X10, urxvt and SGR packets; their coordinate encodings differ.
        data = data[2:]
        if data.startswith('M'):
            button = ord(data[1]) - 32
        else:
            button = int(data.lstrip('<').split(';')[0])
            if not data.startswith('<'):
                button -= 32
        button &= ~28
        if button in {64, 65} and (data.startswith('M') or data.endswith('M')):
            direction = -3 if button == 64 else 3
    return direction


def within_window(position, x, y):
    return (position.xpos <= x < position.xpos + position.width
            and position.ypos <= y < position.ypos + position.height)


def mouse_position(key, event):
    """Return layout-relative coordinates and whether this packet ends a drag."""
    data = event.data[2:]
    if key == Keys.WindowsMouseEvent:
        pieces = event.data.split(';')
        x, y = int(pieces[2]), int(pieces[3])
        released = pieces[1] == MouseEventType.MOUSE_UP.value
        output = event.app.output
        if hasattr(output, 'get_win32_screen_buffer_info'):
            screen_info = output.get_win32_screen_buffer_info()
            y -= screen_info.dwCursorPosition.Y - event.app.renderer._cursor_pos.y
    elif data.startswith('M'):
        button, x, y = (ord(c) - 32 for c in data[1:])
        released = button & 3 == 3
    else:
        button, x, y = map(int, data.lstrip('<')[:-1].split(';'))
        released = data.endswith('m') or (not data.startswith('<') and button & 3 == 3)
    if key == Keys.Vt100MouseEvent:
        x -= 1
        y -= 1 + event.app.renderer.rows_above_layout
    return x, y, released
