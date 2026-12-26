"""Optional updates and live terminal download progress for portable installations."""

import math
import tarfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .config import user_directory, write_private
from .tables import get_cwidth


UPDATE_SOURCE = 'http://124.221.221.10:8765'
UPDATE_CHECK_COOLDOWN = 6 * 3600

UPDATE_STYLES = {
    'update.box': 'bg:#34373d #e5e7eb',
    'update.border': 'bg:#34373d #6b7888',
    'update.title': 'bg:#34373d #9adcec bold',
    'update.version': 'bg:#34373d #e5e7eb bold',
    'update.stage': 'bg:#34373d #e5e7eb bold',
    'update.accent': 'bg:#34373d #7dcfff bold',
    'update.bar.fill': 'bg:#34373d #7dcfff',
    'update.bar.done': 'bg:#34373d #a6e3a1',
    'update.bar.warn': 'bg:#34373d #e5c07b',
    'update.bar.track': 'bg:#34373d #525866',
    'update.pct': 'bg:#34373d #9adcec bold',
    'update.muted': 'bg:#34373d #9aa3b2',
    'update.value': 'bg:#34373d #e5e7eb',
    'update.warn': 'bg:#34373d #e5c07b bold',
    'update.ok': 'bg:#34373d #a6e3a1 bold',
}

_STAGES = {
    'manifest': ('•', 'class:update.accent', '正在校验版本清单', '准备中'),
    'connecting': ('•', 'class:update.accent', '正在连接更新源', '连接中'),
    'downloading': ('•', 'class:update.accent', '正在下载更新包', '下载中'),
    'downloaded': ('•', 'class:update.accent', '下载完成，准备校验', '100.0%'),
    'verifying': ('•', 'class:update.accent', '正在校验 SHA-256 完整性', '100.0%'),
    'extracting': ('•', 'class:update.accent', '正在解压版本文件', '100.0%'),
    'precompiling': ('•', 'class:update.accent', '正在预编译字节码', '100.0%'),
    'installing': ('•', 'class:update.ok', '正在写入启动命令', '100.0%'),
    'done': ('✓', 'class:update.ok', '更新安装完成', '100.0%'),
    'retrying': ('!', 'class:update.warn', '连接中断，准备重试', '重试中'),
}


def _format_size(size):
    value = float(max(0, size))
    for unit in ('B', 'KiB', 'MiB'):
        if value < 1024 or unit == 'MiB':
            return f'{value:.0f} B' if unit == 'B' else f'{value:.1f} {unit}'
        value /= 1024


def _format_duration(seconds):
    total = max(0, int(round(seconds)))
    if total < 60:
        return f'{total}s'
    minutes, rem = divmod(total, 60)
    return f'{minutes}m {rem:02d}s'


def _fit_text(text, budget):
    if budget <= 0:
        return ''
    if get_cwidth(text) <= budget:
        return text
    if budget == 1:
        return '…'
    used, cut = 0, 0
    for index, char in enumerate(text):
        width = get_cwidth(char)
        if used + width > budget - 1:
            break
        used += width
        cut = index + 1
    return text[:cut] + '…'


def _fragments_width(fragments):
    return sum(get_cwidth(text) for _, text in fragments)


def _clip_fragments(fragments, budget):
    if budget <= 0:
        return []
    if _fragments_width(fragments) <= budget:
        return list(fragments)
    result, used = [], 0
    for style, text in fragments:
        remaining = budget - used
        if remaining <= 0:
            break
        width = get_cwidth(text)
        if width <= remaining:
            result.append((style, text))
            used += width
        else:
            clipped = _fit_text(text, remaining)
            if clipped:
                result.append((style, clipped))
            break
    return result


def _pad_fragments(fragments, width, fill_style='class:update.box'):
    clipped = _clip_fragments(fragments, width)
    pad = width - _fragments_width(clipped)
    if pad > 0:
        clipped.append((fill_style, ' ' * pad))
    return clipped


def _split_row(left, right, width):
    if not right:
        return _pad_fragments(left, width)
    left_width, right_width = _fragments_width(left), _fragments_width(right)
    if left_width + right_width + 2 <= width:
        gap = width - left_width - right_width
        return [*left, ('class:update.box', ' ' * gap), *right]
    avail_right = width - left_width - 2
    if avail_right >= 12:
        trimmed = _clip_fragments(right, avail_right)
        gap = width - left_width - _fragments_width(trimmed)
        return [*left, ('class:update.box', ' ' * max(1, gap)), *trimmed]
    return _pad_fragments(left, width)


def _box_row(parts, inner_width, pad, margin):
    content = _pad_fragments(parts, inner_width - pad * 2)
    return [
        ('', ' ' * margin),
        ('class:update.border', '│'),
        ('class:update.box', ' ' * pad),
        *content,
        ('class:update.box', ' ' * pad),
        ('class:update.border', '│'),
    ]


def _border_top(title_parts, box_width, margin):
    inner = box_width - 2
    clipped = _clip_fragments(title_parts, max(0, inner - 4))
    used = _fragments_width(clipped)
    fill = max(1, inner - used - 3)
    return [
        ('', ' ' * margin),
        ('class:update.border', '╭─ '),
        *clipped,
        ('class:update.border', ' ' + '─' * fill + '╮'),
    ]


def _border_bottom(hint, box_width, margin):
    inner = box_width - 2
    if not hint or inner < 8:
        return [('', ' ' * margin), ('class:update.border', '╰' + '─' * inner + '╯')]
    label = _fit_text(hint, max(1, inner - 4))
    fill = max(1, inner - get_cwidth(label) - 3)
    return [
        ('', ' ' * margin),
        ('class:update.border', '╰' + '─' * fill + ' '),
        ('class:update.muted', label),
        ('class:update.border', ' ─╯'),
    ]


def _progress_bar(ratio, width, *, tick, color, fill_style, track_style='class:update.bar.track'):
    if width <= 0:
        return []
    fill_char = '━' if color else '█'
    track_char = '─' if color else '░'
    if ratio is None:
        pulse = max(2, min(width - 1, width // 5)) if width >= 4 else 1
        span = max(1, width - pulse)
        step = tick % (span * 2)
        pos = step if step <= span else span * 2 - step
        parts = []
        if pos > 0:
            parts.append((track_style, track_char * pos))
        parts.append((fill_style, fill_char * pulse))
        if pos + pulse < width:
            parts.append((track_style, track_char * (width - pos - pulse)))
        return parts
    clamped = max(0.0, min(1.0, ratio))
    exact = clamped * width
    filled = int(exact)
    parts = []
    if filled > 0:
        parts.append((fill_style, fill_char * filled))
    rem = width - filled
    if rem > 0 and color and (exact - filled) >= 0.35 and clamped < 1.0:
        parts.append((fill_style, '╸'))
        rem -= 1
    if rem > 0:
        parts.append((track_style, track_char * rem))
    return parts


_EVENT_FIELDS = (
    ('stage', 'stage', str, True),
    ('host', 'source_host', str, True),
    ('route', 'route', str, True),
    ('filename', 'filename', str, True),
    ('error', 'error', str, True),
    ('sha256', 'expected_sha256', str, True),
    ('downloaded', 'downloaded', int, False),
    ('total', 'total', int, True),
    ('speed', 'speed', float, False),
    ('eta', 'eta', None, False),
    ('idle', 'idle', float, False),
    ('stalled', 'stalled', bool, False),
    ('attempt', 'attempt', int, False),
    ('max_attempts', 'max_attempts', int, False),
    ('retry_in', 'retry_in', float, False),
    ('verified', 'verified', bool, False),
    ('reused', 'reused', bool, False),
)


class UpdateProgress:
    """Thread-safe live download card rendered inside the enhanced terminal."""

    def __init__(self, current_version, target_version, manifest, source, *,
                 color=True, on_change=None):
        self.current_version = current_version
        self.target_version = target_version
        self.filename = manifest.get('filename') or f'miniagent-{target_version}.tar.gz'
        self.expected_size = int(manifest.get('size') or 0)
        self.expected_sha256 = str(manifest.get('sha256') or '')
        self.source_host = urlsplit(source).netloc.rsplit('@', 1)[-1] or source
        self.color = color
        self._on_change = on_change
        self.cancel_event = None
        self._lock = threading.Lock()
        self.started_at = time.monotonic()
        self.stage = 'manifest'
        self.route = 'direct'
        self.downloaded = 0
        self.total = self.expected_size
        self.speed = 0.0
        self.avg_speed = 0.0
        self.eta = None
        self.idle = 0.0
        self.stalled = False
        self.attempt = 1
        self.max_attempts = 3
        self.retry_in = 0.0
        self.error = ''
        self.verified = False
        self.reused = False

    def total_elapsed(self):
        return max(0.0, time.monotonic() - self.started_at)

    def update(self, event):
        if not isinstance(event, dict):
            return
        with self._lock:
            for key, attr, cast, truthy in _EVENT_FIELDS:
                if key not in event:
                    continue
                value = event[key]
                if truthy and not value:
                    continue
                setattr(self, attr, cast(value) if cast is not None else value)
            if event.get('stage') == 'downloaded' and 'speed' in event:
                self.avg_speed = self.speed
        if self._on_change is not None:
            self._on_change()

    def _cancelling(self):
        return bool(self.cancel_event is not None and self.cancel_event.is_set())

    def footer(self):
        if self._cancelling():
            return ' 正在取消更新…'
        return ' 正在更新 MiniAgent · Esc / Ctrl+C 取消更新'

    def _snapshot(self):
        with self._lock:
            return dict(
                stage=self.stage, route=self.route, host=self.source_host,
                filename=self.filename, downloaded=self.downloaded, total=self.total,
                speed=self.speed, avg_speed=self.avg_speed, eta=self.eta,
                idle=self.idle, stalled=self.stalled, attempt=self.attempt,
                max_attempts=self.max_attempts, retry_in=self.retry_in,
                error=self.error, verified=self.verified, reused=self.reused,
                sha256=self.expected_sha256, elapsed=self.total_elapsed(),
                cancelling=self._cancelling(),
            )

    def _stage_info(self, state):
        if state['cancelling']:
            return '!', 'class:update.warn', '正在取消更新…', '取消中'
        stage = state['stage']
        icon, style, label, badge = _STAGES.get(stage, _STAGES['downloading'])
        if stage == 'downloading' and state['stalled']:
            return '!', 'class:update.warn', '等待服务器响应', badge
        if stage == 'connecting' and state['attempt'] > 1:
            return icon, style, f"正在重新连接更新源 ({state['attempt']}/{state['max_attempts']})", badge
        if stage == 'retrying':
            return icon, style, f"连接中断，准备重试 ({state['attempt']}/{state['max_attempts']})", badge
        if stage == 'installing' and state['reused']:
            return icon, style, '正在切换至已校验版本', badge
        return icon, style, label, badge

    def _bar_state(self, state, badge):
        stage = state['stage']
        if state['cancelling'] or stage == 'retrying':
            return None, badge, 'class:update.bar.warn', 'class:update.warn'
        if stage in ('downloaded', 'verifying', 'extracting', 'precompiling', 'installing', 'done'):
            done = stage in ('installing', 'done')
            fill = 'class:update.bar.done' if done else 'class:update.bar.fill'
            pct_style = 'class:update.ok' if done else 'class:update.pct'
            return 1.0, '100.0%', fill, pct_style
        if stage == 'downloading' and state['total'] > 0:
            ratio = min(1.0, state['downloaded'] / state['total'])
            fill = 'class:update.bar.warn' if state['stalled'] else 'class:update.bar.fill'
            return ratio, f'{ratio * 100:5.1f}%', fill, 'class:update.pct'
        return None, badge, 'class:update.bar.fill', 'class:update.muted'

    def _metrics_row(self, state, width):
        stage = state['stage']
        sep = ('class:update.border', '  ·  ' if width >= 54 else ' · ')
        if stage == 'retrying':
            wait = max(1, math.ceil(state['retry_in']))
            reason = state['error'] or '网络波动'
            return [('class:update.muted', '原因 '), ('class:update.warn', reason),
                    sep, ('class:update.value', f'{wait}s 后重试')]
        if stage == 'downloading':
            return self._download_metrics(state, width, sep)
        if stage in ('downloaded', 'verifying'):
            parts = [('class:update.muted', '大小 '), ('class:update.value', _format_size(state['downloaded'] or state['total']))]
            if state['avg_speed'] > 0:
                parts.extend([sep, ('class:update.muted', '均速 '), ('class:update.value', f"{_format_size(state['avg_speed'])}/s")])
            return parts
        if stage in ('extracting', 'precompiling', 'installing', 'done'):
            parts = [('class:update.ok', 'SHA-256 已校验')]
            if state['reused']:
                parts.extend([sep, ('class:update.value', '复用本地已校验版本')])
            elif state['total']:
                parts.extend([sep, ('class:update.muted', '包大小 '), ('class:update.value', _format_size(state['total']))])
            return parts
        if state['total']:
            return [('class:update.muted', '更新包 '), ('class:update.value', _format_size(state['total'])),
                    sep, ('class:update.muted', '等待服务器开始传输')]
        return [('class:update.muted', '正在与更新源建立连接…')]

    def _download_metrics(self, state, width, sep):
        downloaded = _format_size(state['downloaded'])
        rate = f"{_format_size(state['speed'])}/s"
        if state['total'] > 0:
            total = _format_size(state['total'])
            eta = f"约 {_format_duration(state['eta'])}" if state['eta'] is not None else '计算中'
            if width >= 54:
                return [('class:update.muted', '已下载 '), ('class:update.value', f'{downloaded} / {total}'),
                        sep, ('class:update.muted', '速度 '), ('class:update.value', rate),
                        sep, ('class:update.muted', '剩余 '), ('class:update.value', eta)]
            parts = [('class:update.value', f'{downloaded}/{total}'), sep, ('class:update.value', rate)]
            if state['eta'] is not None and width >= 38:
                parts.extend([sep, ('class:update.muted', f"剩 {_format_duration(state['eta'])}")])
            return parts
        return [('class:update.muted', '已下载 '), ('class:update.value', downloaded),
                sep, ('class:update.muted', '速度 '), ('class:update.value', rate)]

    def _detail_row(self, state, width):
        route_text = '直连' if state['route'] == 'direct' else '系统代理'
        elapsed = _format_duration(state['elapsed'])
        right = [('class:update.muted', '用时 '), ('class:update.value', elapsed)]
        if state['stalled'] and state['stage'] in ('connecting', 'downloading'):
            left = [('class:update.warn', f"! 已 {int(state['idle'])}s 未收到新数据")]
        elif state['stage'] in ('verifying', 'extracting', 'precompiling', 'installing', 'done') and state['sha256']:
            left = [('class:update.muted', '校验 '), ('class:update.value', f"sha256:{state['sha256'][:12]}…")]
        else:
            source = f"{state['host']} ({route_text})" if width >= 44 else state['host']
            left = [('class:update.muted', '来源 '), ('class:update.value', source)]
        return _split_row(left, right, width)

    def _compact_fragments(self, state, columns):
        icon, style, label, badge = self._stage_info(state)
        ratio, pct, fill, pct_style = self._bar_state(state, badge)
        tick = int(state['elapsed'] * 8)
        bar_width = max(1, columns - get_cwidth(pct) - 3)
        bar_line = [('class:update.box', ' '), *_progress_bar(ratio, bar_width, tick=tick, color=self.color, fill_style=fill),
                    ('class:update.box', ' '), (pct_style, pct)]
        lines = [
            [('class:update.title', _fit_text(f' {icon} 更新 {self.current_version} → {self.target_version}', columns))],
            _clip_fragments(bar_line, columns),
            [(style, _fit_text(f' {label}', columns))],
        ]
        out = []
        for index, row in enumerate(lines):
            out.extend(row)
            if index + 1 < len(lines):
                out.append(('', '\n'))
        return out

    def fragments(self, columns, rows=24):
        state = self._snapshot()
        if columns < 30:
            return self._compact_fragments(state, max(10, columns))
        margin = 2 if columns >= 44 else 1
        box_width = min(columns - margin * 2, 76)
        inner_width = box_width - 2
        pad = 2 if inner_width >= 42 else 1
        content_width = inner_width - pad * 2
        icon, icon_style, stage_label, badge = self._stage_info(state)
        ratio, pct_text, bar_fill, pct_style = self._bar_state(state, badge)
        tick = int(state['elapsed'] * 8)

        title = [('class:update.title', 'MiniAgent 更新'), ('class:update.muted', ' · '),
                 ('class:update.version', f'{self.current_version} → {self.target_version}')]
        stage_left = [(icon_style, icon + ' '), ('class:update.stage', stage_label)]
        stage_right = [('class:update.muted', state['filename'])] if content_width >= 44 else []
        stage_row = _split_row(stage_left, stage_right, content_width)

        pct_width = max(6, get_cwidth(pct_text))
        bar_width = max(6, content_width - pct_width - 2)
        bar_row = [
            *_progress_bar(ratio, bar_width, tick=tick, color=self.color, fill_style=bar_fill),
            ('class:update.box', '  ' + ' ' * max(0, pct_width - get_cwidth(pct_text))),
            (pct_style, pct_text),
        ]
        metrics_row = self._metrics_row(state, content_width)
        detail_row = self._detail_row(state, content_width)
        hint = 'Esc / Ctrl+C 取消更新' if box_width >= 46 else 'Esc/Ctrl+C 取消'

        spacer = _box_row([], inner_width, pad, margin)
        airy = rows >= 18
        box_lines = [[('', '')], _border_top(title, box_width, margin)]
        if airy:
            box_lines.append(spacer)
        box_lines.append(_box_row(stage_row, inner_width, pad, margin))
        box_lines.append(_box_row(bar_row, inner_width, pad, margin))
        if airy:
            box_lines.append(spacer)
        box_lines.append(_box_row(metrics_row, inner_width, pad, margin))
        box_lines.append(_box_row(detail_row, inner_width, pad, margin))
        if airy:
            box_lines.append(spacer)
        box_lines.append(_border_bottom(hint, box_width, margin))
        box_lines.append([('', '')])

        output = []
        for index, line in enumerate(box_lines):
            output.extend(line)
            if index + 1 < len(box_lines):
                output.append(('', '\n'))
        return output


def _supported_version(version):
    # The release builder publishes numeric major.minor.patch versions.
    parts = version.split('.')
    return (all(part.isascii() and part.isdecimal() for part in parts)
            and tuple(map(int, parts)) > tuple(map(int, __version__.split('.'))))


def version_details():
    root = Path(__file__).resolve().parent.parent
    try:
        from ._build import COMMIT
    except ImportError:
        return "Build: source or development installation"
    marker = root / ".release-sha256"
    digest = marker.read_text(encoding="ascii").strip() if marker.is_file() else ""
    release = f"{__version__}-{digest[:16]}" if digest else "unpacked"
    return f"Commit: {COMMIT}\nRelease: {release}\nSHA-256: {digest or 'unknown'}\nUpdate source: {UPDATE_SOURCE}"


def _release_markers():
    release = Path(__file__).resolve().parent.parent
    marker = release / '.release-sha256'
    launcher_record = release / '.launcher-directory'
    if not marker.is_file() or not launcher_record.is_file():
        return None
    return release, marker, launcher_record


def _cooldown_active(stamp_path, cooldown):
    if cooldown <= 0:
        return False
    try:
        last = float(stamp_path.read_text(encoding='ascii').strip())
    except (OSError, ValueError):
        return False
    return 0 <= time.time() - last < cooldown


def _touch_check_stamp(stamp_path):
    try:
        stamp_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp_path.write_text(f'{int(time.time())}\n', encoding='ascii')
    except OSError:
        pass


def _probe_update(marker, launcher_record, *, ignore_skipped=False):
    from . import _installer as installer  # Included by the portable release builder.

    skipped = user_directory() / 'skipped-update'
    installed_digest = marker.read_text(encoding='ascii').strip()
    manifest = installer.release_manifest(installer.download(
        UPDATE_SOURCE + '/manifest.json', 16_384, timeout=2, direct=True, quiet=True))
    version, digest = manifest['version'], manifest['sha256']
    if digest == installed_digest or not _supported_version(version):
        return None
    if not ignore_skipped and skipped.is_file() and skipped.read_text(encoding='ascii').strip() == digest:
        return None
    bin_dir = Path(launcher_record.read_text(encoding='utf-8'))
    return installer, manifest, version, digest, bin_dir, skipped


def start_background_update_check(ui, *, cooldown=UPDATE_CHECK_COOLDOWN):
    """Check for portable release updates without blocking interactive startup."""
    markers = _release_markers()
    if markers is None:
        return None
    _, marker, launcher_record = markers
    stamp = user_directory() / 'last-update-check'
    if _cooldown_active(stamp, cooldown):
        return None

    def worker():
        _touch_check_stamp(stamp)
        try:
            found = _probe_update(marker, launcher_record)
        except (OSError, ValueError, KeyboardInterrupt):
            return
        if found is None:
            return
        _, manifest, version, _, _, _ = found
        size_note = f'（{_format_size(manifest["size"])}）' if manifest.get('size') else ''
        ui.notice(f'发现 MiniAgent 更新 {__version__} → {version}{size_note}；输入 /update 查看并安装。')

    thread = threading.Thread(target=worker, name='miniagent-update-check', daemon=True)
    thread.start()
    return thread


def check_for_update(ui, *, announce_current=False):
    markers = _release_markers()
    if markers is None:
        if announce_current:
            ui.notice('当前为源码或开发安装，不支持在线更新。')
        return False
    release, marker, launcher_record = markers
    _touch_check_stamp(user_directory() / 'last-update-check')
    try:
        found = _probe_update(marker, launcher_record, ignore_skipped=announce_current)
    except (OSError, ValueError, KeyboardInterrupt) as error:
        if announce_current:
            ui.notice(f'检查更新失败：{error}')
        return False
    if found is None:
        if announce_current:
            ui.notice(f'当前已是最新版本（MiniAgent {__version__}）。')
        return False
    installer, manifest, version, digest, bin_dir, skipped = found

    try:
        size_note = f'（{_format_size(manifest["size"])}）' if manifest.get('size') else ''
        choice = ui.choose(f'发现 MiniAgent 更新 {__version__} → {version}{size_note}。更新源使用 HTTP，请仅在信任当前网络时安装。', [
            ('later', '稍后'), ('install', '立即更新'), ('skip', '跳过此构建'),
        ])
    except (EOFError, KeyboardInterrupt):
        return False
    try:
        if choice == 'skip':
            write_private(skipped, digest + '\n')
        elif choice == 'install':
            _run_install(ui, installer, release.parent.parent, bin_dir, manifest, version)
            return True
    except KeyboardInterrupt:
        ui.notice('已取消更新，继续使用当前版本。')
    except (OSError, ValueError, tarfile.TarError) as error:
        ui.notice(f'未能完成更新操作，继续使用当前版本。{error}')
    return False


def _run_install(ui, installer, prefix, bin_dir, manifest, version):
    if getattr(ui, 'editor', None) is None:
        ui.notice('正在下载并校验更新…')
        installer.install(UPDATE_SOURCE, prefix, bin_dir, expected=manifest, direct=True)
        ui.notice(f'MiniAgent {version} 已安装。请重新运行 miniagent。')
        return
    card = UpdateProgress(
        __version__, version, manifest, UPDATE_SOURCE,
        color=bool(getattr(ui, 'color', True)),
        on_change=getattr(ui, '_changed', None),
    )

    def perform():
        card.cancel_event = getattr(ui, '_cancel_event', None)
        ui.live_card = card
        if hasattr(ui, '_changed'):
            ui._changed()
        try:
            return installer.install(
                UPDATE_SOURCE, prefix, bin_dir, expected=manifest, direct=True,
                on_progress=card.update, cancel_event=card.cancel_event,
            )
        finally:
            ui.live_card = None
            if hasattr(ui, '_changed'):
                ui._changed()

    ui.run_action(perform)
    if card.reused:
        ui.notice(f'MiniAgent {version} 已就绪（复用已校验版本）。请重新运行 miniagent。')
    elif card.downloaded:
        elapsed = _format_duration(card.total_elapsed())
        ui.notice(f'MiniAgent {version} 已安装（{_format_size(card.downloaded)}，用时 {elapsed}，SHA-256 已校验）。请重新运行 miniagent。')
    else:
        ui.notice(f'MiniAgent {version} 已安装。请重新运行 miniagent。')
