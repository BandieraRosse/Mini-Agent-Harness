"""Optional updates for portable installations."""

import tarfile
from pathlib import Path

from . import __version__
from .config import user_directory, write_private


UPDATE_SOURCE = 'http://124.221.221.10:8765'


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


def check_for_update(ui):
    release = Path(__file__).resolve().parent.parent
    marker = release / '.release-sha256'
    launcher_record = release / '.launcher-directory'
    if not marker.is_file() or not launcher_record.is_file():
        return False

    from . import _installer as installer  # Included by the portable release builder.

    skipped = user_directory() / 'skipped-update'
    try:
        installed_digest = marker.read_text(encoding='ascii').strip()
        manifest = installer.release_manifest(installer.download(
            UPDATE_SOURCE + '/manifest.json', 16_384, timeout=2, direct=True, quiet=True))
        version, digest = manifest['version'], manifest['sha256']
        if digest == installed_digest or not _supported_version(version):
            return False
        if skipped.is_file() and skipped.read_text(encoding='ascii').strip() == digest:
            return False
        bin_dir = Path(launcher_record.read_text(encoding='utf-8'))
    except (OSError, ValueError, KeyboardInterrupt):
        return False

    try:
        choice = ui.choose(f'发现 MiniAgent 更新 {__version__} → {version}。更新源使用 HTTP，请仅在信任当前网络时安装。', [
            ('later', '稍后'), ('install', '立即更新'), ('skip', '跳过此构建'),
        ])
    except (EOFError, KeyboardInterrupt):
        return False
    try:
        if choice == 'skip':
            write_private(skipped, digest + '\n')
        elif choice == 'install':
            ui.notice('正在下载并校验更新…')
            installer.install(UPDATE_SOURCE, release.parent.parent, bin_dir, expected=manifest, direct=True)
            ui.notice(f'MiniAgent {version} 已安装。请重新运行 miniagent。')
            return True
    except KeyboardInterrupt:
        ui.notice('已取消更新，继续使用当前版本。')
    except (OSError, ValueError, tarfile.TarError) as error:
        ui.notice(f'未能完成更新操作，继续使用当前版本。{error}')
    return False
