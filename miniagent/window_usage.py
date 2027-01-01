"""Per-context accounting. Only the current row travels in the append journal."""
from .budget import add_usage


def active_turn(data):
    return data.get('turn_usage', {}).get(str((data.get('active_turn') or {}).get('start')))


def count(data):
    return data.get('window_offset', 0) + len(data.get('closed_windows', ()))


def record(data, counts):
    row = data.get('current_window', {}).copy()
    row['requests'] = row.get('requests', 0) + 1
    add_usage(row, counts)
    data['current_window'] = row


def checkpoint(data):
    # Include fallback transitions, but never a failed attempt or a preview-only save.
    row = data.get('current_window', {})
    return dict(closed_windows=[*data.get('closed_windows', ()), row], current_window={})


def rows(data):
    closed = data.get('closed_windows', [])
    if not isinstance(closed, list):
        raise ValueError('Invalid window usage')
    if 'current_window' not in data and data['messages']:
        reports = data.get('compact_reports')
        data['window_offset'] = max(len(reports) if isinstance(reports, list) else 0, data.get('compact_round', 0))
        data['current_window'] = {'partial': True}
    if type(data.get('window_offset', 0)) is not int or data.get('window_offset', 0) < 0:
        raise ValueError('Invalid window offset')
    for row in (*closed, data.get('current_window', {})):
        if (not isinstance(row, dict) or type(row.get('requests', 0)) is not int or row.get('requests', 0) < 0
                or type(row.get('partial', False)) is not bool):
            raise ValueError('Invalid window usage entry')
        yield row


def show(ui, data):
    closed = data.get('closed_windows', [])
    first = count(data) - len(closed) + 1
    ui.print('按压缩分窗 · 累计用量（输入含缓存，输出含推理）\n压缩请求计入结束的窗口，非当前上下文占用。')
    rows = [('窗口', '请求', '输入', '含缓存', '输出', '含推理', '合计')]
    windows = (*closed, data.get('current_window', {}))
    if first > 1 or any(row.get('partial') for row in windows):
        ui.notice('旧会话未记录分窗用量，无法还原的部分标为未知。')
    for index, row in enumerate(reversed(windows)):
        def total(*keys):
            values = [row[k] for k in keys if k in row]
            missing = row.get('partial') or any(row.get(k + '_missing') for k in keys)
            if not values and missing:
                return '未知'
            return f'{sum(values):,}' + ('+未知' if missing else '')

        title = f'#{first + len(closed) - index}' + ('' if index else ' 当前')
        rows.append((title, total('requests'), total('prompt'), total('cached'), total('completion'),
                     total('reasoning'), total('prompt', 'completion')))
    ui.table(rows)
