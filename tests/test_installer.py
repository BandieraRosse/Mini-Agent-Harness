"""Offline checks for standalone installer configuration."""

import importlib.util
import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]


class InstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("standalone_installer", ROOT / "scripts" / "install.py")
        cls.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.installer)


    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin_dir = self.root / "local bin"

    def test_path_setup_preserves_existing_settings_and_is_idempotent(self):
        home = self.root / "home"
        home.mkdir()
        profile = home / ".profile"
        rc = home / ".bashrc"
        profile.write_text("# Existing profile\nexport EDITOR=vi\n", encoding="utf-8")
        rc.write_text("# Existing bash settings\n", encoding="utf-8")
        for _ in range(2):
            line = self.path_setup(home, self.bin_dir, "/bin/bash")
        self.assertTrue(profile.read_text(encoding="utf-8").startswith("# Existing profile\nexport EDITOR=vi\n"))
        self.assertTrue(rc.read_text(encoding="utf-8").startswith("# Existing bash settings\n"))
        for path in (profile, rc):
            self.assertEqual(path.read_text(encoding="utf-8").count("# MiniAgent command"), 1)
        self.assertEqual(line, 'export PATH=' + shlex.quote(str(self.bin_dir.resolve())) + ':"$PATH"')

    def path_setup(self, home, bin_dir, shell):
        environment = {"SHELL": shell} if shell else {}
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.installer.Path, "home", return_value=home))
            stack.enter_context(patch.object(self.installer, "WINDOWS", False))
            stack.enter_context(patch.dict(os.environ, environment, clear=True))
            if os.name == "nt":
                # Only this POSIX simulation needs a stand-in. Linux exercises real flock.
                lock = MagicMock(spec=["flock", "LOCK_EX"])
                stack.enter_context(patch.dict(sys.modules, {"fcntl": lock}))
            result = self.installer.add_to_path(bin_dir)
            if os.name == "nt":
                self.assertEqual(lock.flock.call_count, 2 if shell in ("/bin/bash", "/bin/zsh") else 1)
            return result

    @staticmethod
    def shell_home(home):
        # A drive colon would split a POSIX PATH entry. Expand HOME after tokenization.
        return "$HOME/." if os.name == "nt" else str(home)

    def test_path_setup_adds_one_block_per_shell_file(self):
        home = self.root / "home"
        home.mkdir()
        for shell in ("/bin/bash", "/bin/bash", "/bin/zsh", None, "/bin/bash"):
            self.path_setup(home, self.bin_dir, shell)
        for name in (".profile", ".bashrc", ".zshrc"):
            text = (home / name).read_text(encoding="utf-8")
            self.assertEqual(text.count("case \":$PATH:\" in"), 1, name)
        self.path_setup(home, Path(str(self.bin_dir) + "/"), "/bin/bash")
        self.assertEqual((home / ".bashrc").read_text(encoding="utf-8").count("# MiniAgent command"), 1)

    def test_path_setup_skips_equivalent_existing_lines(self):
        forms = ('export PATH="$HOME/bin:$PATH"', 'PATH=$PATH:$HOME/bin', "export PATH='~/bin':$PATH",
                 'export PATH="${HOME}/bin:$PATH"', 'export PATH=$HOME/bin/:$PATH',
                 'export PATH="/written/by/hand/bin:$PATH"')
        for form in forms:
            with self.subTest(form=form):
                home = self.root / ("home" + str(abs(hash(form))))
                home.mkdir()
                rc = home / ".bashrc"
                original = form.replace("/written/by/hand", self.shell_home(home)) + "\n"
                rc.write_text(original, encoding="utf-8")
                self.path_setup(home, home / "bin", "/bin/bash")
                self.assertEqual(rc.read_text(encoding="utf-8"), original)
                self.assertEqual((home / ".profile").read_text(encoding="utf-8").count("# MiniAgent command"), 1)

    def test_path_setup_reuses_directory_already_added_by_legacy_line(self):
        home = self.root / "home"
        home.mkdir()
        directory = home / "local bin"
        entry = self.shell_home(home) + "/local bin"
        rc = home / ".bashrc"
        legacy = '# rc\n\n# MiniAgent command\nexport PATH="' + entry + '":"$PATH"\n'
        rc.write_text(legacy, encoding="utf-8")
        profile = home / ".profile"
        original = '# profile\n\nexport PATH="' + entry + ':$PATH"\n'
        profile.write_text(original, encoding="utf-8")
        self.path_setup(home, directory, "/bin/bash")
        self.assertEqual(rc.read_text(encoding="utf-8"), legacy)
        self.assertEqual(profile.read_text(encoding="utf-8"), original)
        if os.name == "posix" and shutil.which("sh"):
            result = subprocess.run(
                ["sh", "-c", '. "$HOME/.bashrc" && printf "%s" "$PATH"'],
                env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, f"{directory}:/usr/bin:/bin")

    @unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "Requires POSIX shell")
    def test_sourcing_startup_files_never_repeats_the_directory(self):
        home = self.root / "home"
        home.mkdir()
        self.path_setup(home, self.bin_dir, "/bin/bash")
        profile = home / ".profile"
        profile.write_text(profile.read_text(encoding="utf-8")
                           + '\nif [ -n "$BASH_VERSION" ]; then . "$HOME/.bashrc"; fi\n', encoding="utf-8")
        script = 'PATH=/usr/bin:/bin; . "$HOME/.profile"; . "$HOME/.bashrc"; . "$HOME/.profile"; echo "$PATH"'
        result = subprocess.run(["sh", "-c", script], env={"HOME": str(home)}, capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().split(":").count(str(self.bin_dir.resolve())), 1)

    def test_path_block_stays_valid_for_unusual_directory_names(self):
        home = self.root / "home"
        home.mkdir()
        directory = self.root / 'we"ird $dir'
        self.path_setup(home, directory, "/bin/sh")
        block = (home / ".profile").read_text(encoding="utf-8")
        self.assertIn('we\\"ird \\$dir', block)

    def bundle(self, entry=b"# Test release\n"):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name in ("agent.py", "miniagent/__init__.py"):
                content = entry if name == "agent.py" else b"# Test release\n"
                member = tarfile.TarInfo("miniagent-1.0.0/" + name)
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
        data = stream.getvalue()
        manifest = {"version": "1.0.0", "python_min": "3.10", "filename": "miniagent-1.0.0.tar.gz",
                    "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        return json.dumps(manifest).encode(), data

    def test_windows_install_upgrade_and_failed_download_preserve_launcher(self):
        prefix = self.root / "中文 app % name!"
        manifest, data = self.bundle()
        with patch.object(self.installer, "WINDOWS", True), patch.dict(os.environ, {'PATH': str(self.bin_dir)}):
            for downloads in ([manifest, data], [manifest]):
                with patch.object(self.installer, "download", side_effect=downloads) as download:
                    installed, launcher = self.installer.install("https://example.test", prefix, self.bin_dir)
                self.assertEqual(download.call_count, len(downloads))
                self.assertEqual(launcher.name, "miniagent.cmd")
                self.assertEqual((self.bin_dir / 'ma.cmd').read_bytes(), launcher.read_bytes())
                text = launcher.read_text(encoding="utf-8")
                self.assertIn("setlocal DisableDelayedExpansion", text)
                self.assertIn("中文 app %% name!", text)
                self.assertIn('" %*', text)
                self.assertTrue((prefix / "releases" / ("1.0.0-" + installed["sha256"][:16]) / "agent.py").is_file())
                release_dir = prefix / "releases" / ("1.0.0-" + installed["sha256"][:16])
                self.assertTrue(any(release_dir.rglob("agent*.pyc")))
                self.assertTrue(any((release_dir / "miniagent").rglob("__init__*.pyc")))
            original = launcher.read_bytes()
            new_manifest, new_data = self.bundle(b"# Updated release\n")
            with patch.object(self.installer, "download", side_effect=[new_manifest, b"bad"]):
                with self.assertRaisesRegex(ValueError, "checksum/size mismatch"):
                    self.installer.install("https://example.test", prefix, self.bin_dir)
            self.assertEqual(launcher.read_bytes(), original)
            with patch.object(self.installer, "download", side_effect=[new_manifest, new_data]) as download:
                updated, _ = self.installer.install("https://example.test", prefix, self.bin_dir)
            self.assertEqual(download.call_count, 2)
            self.assertNotEqual(installed["sha256"], updated["sha256"])
            self.assertIn(updated["sha256"][:16], launcher.read_text(encoding="utf-8"))
            self.assertTrue((prefix / "releases" / ("1.0.0-" + installed["sha256"][:16])).is_dir())

    def test_installed_release_recreates_launcher_using_only_manifest(self):
        prefix = self.root / "app"
        manifest, data = self.bundle()
        with patch.object(self.installer, "download", side_effect=[manifest, data]):
            _, launcher = self.installer.install("https://example.test", prefix, self.bin_dir)
        original = launcher.read_bytes()
        launcher.unlink()
        with patch.object(self.installer, "download", return_value=manifest) as download:
            self.installer.install("https://example.test", prefix, self.bin_dir)
        download.assert_called_once_with("https://example.test/manifest.json", 16_384, direct=False)
        self.assertEqual(launcher.read_bytes(), original)

    def test_unverified_release_is_not_downloaded_or_replaced(self):
        manifest, _ = self.bundle()
        digest = json.loads(manifest)["sha256"]
        for invalid in ("wrong digest", "missing agent", "missing package entry", "symlink", "dangling symlink"):
            with self.subTest(invalid=invalid):
                prefix = self.root / invalid
                release = prefix / "releases" / ("1.0.0-" + digest[:16])
                outside = self.root / (invalid + " target")
                release.parent.mkdir(parents=True)
                if "symlink" in invalid:
                    if invalid == "symlink":
                        outside.mkdir()
                    try:
                        release.symlink_to(outside, target_is_directory=True)
                    except (OSError, NotImplementedError):
                        continue  # Some Windows environments cannot create symlinks.
                    original_target = release.readlink()
                else:
                    (release / "miniagent").mkdir(parents=True)
                    (release / ".release-sha256").write_text("0" * 64 if invalid == "wrong digest" else digest)
                    if invalid != "missing agent":
                        (release / "agent.py").touch()
                    if invalid != "missing package entry":
                        (release / "miniagent/__init__.py").touch()
                with patch.object(self.installer, "download", return_value=manifest) as download:
                    with self.assertRaisesRegex(ValueError, "not a verified MiniAgent installation"):
                        self.installer.install("https://example.test", prefix, self.bin_dir)
                download.assert_called_once()
                self.assertFalse((release / ".launcher-directory").exists())
                self.assertFalse(self.bin_dir.exists())
                if "symlink" in invalid:
                    self.assertEqual(release.readlink(), original_target)

    def test_windows_refuses_to_overwrite_unmanaged_command(self):
        self.bin_dir.mkdir()
        launcher = self.bin_dir / "miniagent.cmd"
        launcher.write_text("@echo existing\n", encoding="utf-8")
        with patch.object(self.installer, "WINDOWS", True), patch.object(self.installer, "download") as download:
            with self.assertRaisesRegex(ValueError, "not managed"):
                self.installer.install("https://example.test", self.root / "app", self.bin_dir)
            download.assert_not_called()
        self.assertEqual(launcher.read_text(encoding="utf-8"), "@echo existing\n")

    def test_legacy_update_repairs_only_active_managed_shortcut(self):
        from miniagent import launcher
        manifest, data = self.bundle()
        env = {'PATH': str(self.bin_dir) + os.pathsep + os.environ['PATH'], 'MINIAGENT_LAUNCHER': ''}
        with patch.dict(os.environ, env), patch.object(self.installer, 'download', side_effect=[manifest, data]):
            prefix = self.root / 'app'
            with patch.object(self.installer, 'install_shortcut'):
                _, primary = self.installer.install('https://example.test', prefix, self.bin_dir)
            release = next((prefix / 'releases').iterdir())
            shortcut = primary.with_name('ma' + primary.suffix)
            text = self.installer.launcher_text(release)
            legacy = ''.join(line for line in text.splitlines(True) if 'MINIAGENT_LAUNCHER' not in line)
            self.installer.write_launcher(primary, legacy)
            which = shutil.which

            def lookup(name):
                return which(name, path=str(self.bin_dir)) if name == 'ma' else which(name)

            with patch.object(launcher, '__file__', str(release / 'miniagent/launcher.py')), \
                    patch('miniagent._installer', self.installer, create=True), patch('shutil.which', lookup):
                with patch.object(self.installer, 'write_launcher', side_effect=PermissionError):
                    self.assertFalse(launcher.shortcut_available())
                self.assertTrue(launcher.shortcut_available())
                self.assertEqual(shortcut.read_text(encoding='utf-8'), text)
                with patch.object(self.installer, 'write_launcher') as write:
                    os.environ['MINIAGENT_LAUNCHER'] = str(shortcut)
                    self.assertFalse(launcher.shortcut_available())
                    write.assert_not_called()
                self.installer.write_launcher(shortcut, legacy)
                self.assertTrue(launcher.shortcut_available())
                self.assertEqual(shortcut.read_text(encoding='utf-8'), text)
                shortcut.write_bytes(b'other')
                self.assertFalse(launcher.shortcut_available())
                self.assertEqual(shortcut.read_bytes(), b'other')
                shortcut.unlink()
                self.installer.write_launcher(primary, self.installer.launcher_text(self.root))
                self.assertFalse(launcher.shortcut_available())
                self.assertFalse(shortcut.exists())

    def test_shortcut_preserves_existing_command_and_respects_path(self):
        self.bin_dir.mkdir()
        shortcut = self.bin_dir / 'ma'
        with patch.object(self.installer, 'WINDOWS', False), patch('sys.stderr', new_callable=io.StringIO) as err:
            shortcut.write_bytes(b'\xffother')
            self.installer.install_shortcut(self.bin_dir, 'new')
            self.assertEqual(shortcut.read_bytes(), b'\xffother')
            shortcut.unlink()
            with patch('shutil.which', return_value='/usr/bin/ma'):
                self.installer.install_shortcut(self.bin_dir, 'new')
            self.assertFalse(shortcut.exists())
            self.assertEqual(err.getvalue().count('Skipping ma'), 2)

    def test_posix_install_still_generates_shell_launcher(self):
        manifest, data = self.bundle()
        with patch.object(self.installer, "WINDOWS", False), \
                patch.object(self.installer.shutil, "which", side_effect={'sh': '/bin/sh'}.get), \
                patch.object(self.installer, "download", side_effect=[manifest, data]):
            _, launcher = self.installer.install("https://example.test", self.root / "app", self.bin_dir)
        self.assertEqual(launcher.name, "miniagent")
        self.assertEqual((self.bin_dir / 'ma').read_bytes(), launcher.read_bytes())
        self.assertTrue(launcher.read_text(encoding="utf-8").startswith("#!/bin/sh\n"))

    def test_termux_launcher_shell(self):
        shell = "/data/data/com.termux/files/usr/bin/sh"
        with patch.object(self.installer, "WINDOWS", False), \
                patch.object(self.installer.shutil, "which", return_value=shell):
            text = self.installer.launcher_text(self.root)
        self.assertTrue(text.startswith("#!" + shell + "\n"))
        self.assertIn(' "$@"', text)

    @unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "Requires POSIX shell")
    def test_termux_bootstrap_skips_apt_when_requirements_are_ready(self):
        commands = self.root / "commands"
        commands.mkdir()
        log = self.root / "calls"
        helper = (
            "#!" + sys.executable + "\n"
            "import os, pathlib, sys\n"
            "name = pathlib.Path(sys.argv[0]).name\n"
            "with open(os.environ['CALL_LOG'], 'a') as f:\n"
            "    f.write(name + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "if name == 'python': sys.exit(0)\n"
            "if name in ('apt', 'dpkg'): sys.exit(70)\n"
            "if name == 'curl' and sys.argv[1] != '--version':\n"
            "    pathlib.Path(sys.argv[-1]).write_text('test -n \"$PYTHON\"\\n')\n"
        )
        for name in ("pkg", "dpkg", "apt", "curl", "python"):
            command = commands / name
            command.write_text(helper, encoding="utf-8")
            command.chmod(0o755)
        env = dict(os.environ, PATH=str(commands) + os.pathsep + os.environ["PATH"],
                   PREFIX=str(self.root), CALL_LOG=str(log))
        result = subprocess.run(["sh", str(ROOT / "scripts/install-termux.sh"),
                                 "https://example.test"], env=env, capture_output=True,
                                text=True, timeout=10)
        calls = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('跳过 apt 更新与系统升级', result.stdout)
        self.assertFalse(any(call.startswith(('apt ', 'dpkg ')) for call in calls))
        self.assertTrue(any(call.startswith("curl -fsSL --connect-timeout 10 --max-time 15 https://example.test/install.sh -o ") for call in calls))

    @unittest.skipUnless(os.name == "posix" and shutil.which("sh"), "Requires POSIX shell")
    def test_termux_bootstrap_prepares_environment_and_validates_arguments(self):
        commands = self.root / "commands"
        commands.mkdir()
        log = self.root / "calls"
        helper = (
            "#!" + sys.executable + "\n"
            "import os, pathlib, sys\n"
            "name = pathlib.Path(sys.argv[0]).name\n"
            "if name in ('apt', 'dpkg') and os.environ.get('DEBIAN_FRONTEND') != 'noninteractive': sys.exit(71)\n"
            "with open(os.environ['CALL_LOG'], 'a') as f:\n"
            "    f.write(name + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "state = pathlib.Path(os.environ['STATE'])\n"
            "if name == 'python': sys.exit(int(os.environ['OLD_PYTHON'] == '1' and not state.exists()))\n"
            "if name == 'dpkg':\n"
            "    if '--force-confold' not in sys.argv: sys.exit(72)\n"
            "    sys.exit(8 if os.environ['FAILURE'] == 'dpkg' else 0)\n"
            "if name == 'apt' and sys.argv[1] in ('full-upgrade', 'install'):\n"
            "    if 'Dpkg::Options::=--force-confold' not in sys.argv: sys.exit(73)\n"
            "if name == 'apt':\n"
            "    if sys.argv[1] == os.environ['FAILURE']: sys.exit(9)\n"
            "    if sys.argv[1] == 'install':\n"
            "        for package in sys.argv[4:]:\n"
            "            target = pathlib.Path(sys.argv[0]).with_name(package)\n"
            "            target.write_bytes(pathlib.Path(sys.argv[0]).read_bytes())\n"
            "            target.chmod(0o755)\n"
            "        state.touch()\n"
            "if name == 'curl':\n"
            "    if sys.argv[1] == '--version': sys.exit(int(os.environ['BROKEN_CURL']))\n"
            "    pathlib.Path(sys.argv[-1]).write_text('test -n \"$PYTHON\"\\n')\n"
        )
        for name in ("sh", "mktemp", "rm"):
            (commands / name).symlink_to(shutil.which(name))
        state = self.root / "installed"

        def run(*args, missing=(), old_python=False, failure="", prefix=True, broken_curl=False):
            state.unlink(missing_ok=True)
            log.write_text("", encoding="utf-8")
            for name in ("pkg", "dpkg", "apt", "curl", "python"):
                command = commands / name
                command.unlink(missing_ok=True)
                if name not in missing:
                    command.write_text(helper, encoding="utf-8")
                    command.chmod(0o755)
            env = dict(os.environ, PATH=str(commands), PYTHON="", PREFIX=str(self.root) if prefix else "",
                       CALL_LOG=str(log), STATE=str(state), OLD_PYTHON=str(int(old_python)), FAILURE=failure,
                       BROKEN_CURL=str(int(broken_curl)))
            result = subprocess.run([str(commands / "sh"), str(ROOT / "scripts/install-termux.sh"), *args],
                                    env=env, capture_output=True, text=True, timeout=10)
            self.assertNotIn("\x1b[", result.stdout)
            calls = log.read_text(encoding="utf-8").splitlines()
            return result, [c for c in calls if c.startswith(("apt ", "dpkg "))], [
                c for c in calls if c.startswith("curl -fsSL ")]

        upgrade = ["dpkg --force-confold --configure --pending", "apt update -y",
                   "apt full-upgrade -y -o Dpkg::Options::=--force-confold"]
        install = "apt install -y -o Dpkg::Options::=--force-confold "
        for missing, old_python, packages in ((('python',), False, 'python'), ((), True, 'python'),
                                              (('curl',), False, 'curl'), (('python', 'curl'), False, 'python curl')):
            with self.subTest(missing=missing, old_python=old_python):
                result, calls, downloads = run("https://example.test", missing=missing, old_python=old_python)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("速度可能较慢", result.stdout)
                self.assertEqual(calls, upgrade + [install + packages])
                self.assertEqual(len(downloads), 1)
        for index, failure in enumerate(("dpkg", "update", "full-upgrade", "install")):
            with self.subTest(failure=failure):
                result, calls, downloads = run(old_python=True, failure=failure)
                self.assertEqual(result.returncode, 8 if index == 0 else 9, result.stderr)
                self.assertNotIn("安装完毕", result.stdout)
                self.assertEqual(downloads, [])
                self.assertEqual(calls, (upgrade + [install + "python"])[:index + 1])
        for url in ((), ("https://example.test/",)):
            for flags in ((), ("--full-upgrade",)):
                with self.subTest(url=url, flags=flags):
                    result, calls, downloads = run(*url, *flags)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls, upgrade if flags else [])
                    server = url[0].rstrip("/") if url else "http://124.221.221.10:8765"
                    self.assertEqual(len(downloads), 1)
                    self.assertTrue(downloads[0].startswith(f"curl -fsSL --connect-timeout 10 --max-time 15 {server}/install.sh -o "))
        for args in (("--invalid",), ("--full-upgrade", "https://example.test"),
                     ("https://example.test", "--full-upgrade", "extra")):
            with self.subTest(args=args):
                result, calls, downloads = run(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Usage:", result.stderr)
                self.assertEqual(calls + downloads, [])
        for kwargs in ({"prefix": False}, {"missing": ("pkg",)}, {"broken_curl": True}):
            with self.subTest(kwargs=kwargs):
                result, calls, downloads = run(**kwargs)
                self.assertEqual(result.returncode, 1)
                self.assertIn("curl is not usable" if "broken_curl" in kwargs else "inside Termux", result.stderr)
                self.assertEqual(calls + downloads, [])

    def test_windows_user_path_is_preserved_and_case_insensitively_idempotent(self):
        registry = MagicMock()
        registry.REG_SZ, registry.REG_EXPAND_SZ = 1, 2
        value = [r"%USERPROFILE%\existing"]
        registry.QueryValueEx.side_effect = lambda *args: (value[0], registry.REG_EXPAND_SZ)
        registry.SetValueEx.side_effect = lambda key, name, reserved, kind, text: value.__setitem__(0, text)
        with patch.object(self.installer, "WINDOWS", True), \
                patch.dict(sys.modules, {"winreg": registry}), \
                patch.object(self.installer, "notify_environment_change"):
            line = self.installer.add_to_path(self.bin_dir)
            value[0] = value[0].upper()
            self.installer.add_to_path(self.bin_dir)
        registry.SetValueEx.assert_called_once()
        self.assertTrue(value[0].startswith(r"%USERPROFILE%\EXISTING;"))
        self.assertTrue(line.startswith("$env:Path = '"))

    def test_windows_defaults_use_local_app_data(self):
        with patch.object(self.installer, "WINDOWS", True), \
                patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            self.assertEqual(self.installer.default_prefix(), self.root / "MiniAgent")

    @unittest.skipUnless(os.name == "nt", "Requires native Windows cmd.exe")
    def test_native_windows_launcher_preserves_arguments_and_exit_status(self):
        from tests.process_fixtures import SHELL_STARTUP_TIMEOUT

        manifest, data = self.bundle(b"import json, sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(7)\n")
        with patch.object(self.installer, "download", side_effect=[manifest, data]):
            _, launcher = self.installer.install("https://example.test", self.root / "中文 % app!", self.bin_dir)
        result = subprocess.run([str(launcher), "hello world", "中文!"], capture_output=True,
                                text=True, timeout=SHELL_STARTUP_TIMEOUT)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["hello world", "中文!"])
