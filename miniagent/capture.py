"""Local, explicitly requested clipboard or interactive screenshot capture."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .images import read_image


def _command(mode, path):
    if sys.platform == "win32":
        source = "[Windows.Forms.Clipboard]::GetImage()"
        if mode == "screenshot":
            source = """& {
                $f=New-Object Windows.Forms.Form
                $f.FormBorderStyle='None'; $f.Bounds=[Windows.Forms.SystemInformation]::VirtualScreen
                $f.StartPosition='Manual'; $f.Opacity=0.25; $f.TopMost=$true; $f.Cursor='Cross'
                $f.Add_KeyDown({if ($_.KeyCode -eq 'Escape') {$f.Close()}})
                $f.Add_MouseDown({$script:a=[Windows.Forms.Cursor]::Position})
                $f.Add_MouseUp({$script:b=[Windows.Forms.Cursor]::Position; $f.Close()})
                [void]$f.ShowDialog()
                if (!$a -or !$b) {exit 1}
                $w=[Math]::Abs($b.X-$a.X); $h=[Math]::Abs($b.Y-$a.Y)
                $bmp=New-Object Drawing.Bitmap($w,$h)
                $g=[Drawing.Graphics]::FromImage($bmp)
                $g.CopyFromScreen([Math]::Min($a.X,$b.X),[Math]::Min($a.Y,$b.Y),0,0,$bmp.Size)
                $g.Dispose(); $bmp
            }"""
        script = ("$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Windows.Forms; "
                  "Add-Type -AssemblyName System.Drawing; $im=" + source +
                  "; if (!$im) {exit 1}; $im.Save($env:MINIAGENT_CAPTURE,[Drawing.Imaging.ImageFormat]::Png)")
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", script]
    if sys.platform == "darwin":
        if mode == "screenshot":
            return ["screencapture", "-i", "-s", str(path)]
        return ["osascript", "-e", """on run argv
set f to open for access (POSIX file (item 1 of argv)) with write permission
write (the clipboard as «class PNGf») to f
close access f
end run""", str(path)]
    if mode == "paste":
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            return ["wl-paste", "--no-newline", "--type", "image/png"]
        return ["xclip", "-selection", "clipboard", "-target", "image/png", "-out"]
    if shutil.which("gnome-screenshot"):
        return ["gnome-screenshot", "-a", "-f", str(path)]
    if shutil.which("grim") and shutil.which("slurp"):
        region = subprocess.check_output(["slurp"], timeout=60, stderr=subprocess.DEVNULL).decode().strip()
        if not region:
            raise ValueError("已取消截图。")
        return ["grim", "-g", region, str(path)]
    return ["scrot", "-s", str(path)]


def capture(mode):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "capture.png"
        try:
            command = _command(mode, path)
            pipe = command[0] in ("wl-paste", "xclip")
            with open(path if pipe else os.devnull, "wb") as output:
                subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               stdout=output, env={**os.environ, "MINIAGENT_CAPTURE": str(path)},
                               timeout=60 if mode == "screenshot" else 8, check=True)
            return read_image(path)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("未获取图片。请检查本机剪贴板、截图工具及桌面权限，或用 /image 路径。") from exc
