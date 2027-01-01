"""Publish or restore one verified portable build on the Linux distribution host."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading

from . import build_release, distribute, install


ROOT = build_release.ROOT
PUBLIC = ROOT / "dist/releases"
SOURCE = "http://127.0.0.1:8765"


def version_key(version):
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError("Supply VERSION=x.y.z")
    return tuple(map(int, version.split(".")))


def git(*args):
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT, text=True).strip()


def preflight(version):
    if git("branch", "--show-current") != "main" or git("status", "--porcelain"):
        raise ValueError("Release requires a clean main branch")
    commit = git("rev-parse", "HEAD")
    tag = "v" + version
    if git("tag", "--list", tag) and git("rev-list", "-1", tag) != commit:
        raise ValueError(f"{tag} belongs to another commit. Bump the version and update CHANGELOG.md.")
    if record_path(version).exists() and recorded(version)["git_commit"] != commit:
        raise ValueError(f"{version} already archived for another commit. Bump the version and update CHANGELOG.md.")
    for name, prefix in (("miniagent/__init__.py", "__version__ = "), ("pyproject.toml", "version = "),
                         ("CHANGELOG.md", "## ")):
        expected = prefix + (version if name.endswith(".md") else json.dumps(version))
        if expected not in (ROOT / name).read_text(encoding="utf-8").splitlines():
            raise ValueError(f"Version mismatch in {name}")
    return commit


def verify(manifest, data):
    if len(data) != manifest["size"] or hashlib.sha256(data).hexdigest() != manifest["sha256"]:
        raise ValueError("Archive digest or size mismatch")


def encode(value):
    return (json.dumps(value, indent=2) + "\n").encode()


def record_path(version):
    version_key(version)
    return PUBLIC / "history" / (version + ".json")


def recorded(version):
    record = json.loads(record_path(version).read_bytes())
    manifest = install.release_manifest(encode(record["manifest"]))
    if manifest["version"] != version:
        raise ValueError("History version mismatch")
    verify(manifest, distribute._regular_file(PUBLIC, manifest["filename"]).read_bytes())
    return record


def check_candidate(manifest, commit):
    version = manifest["version"]
    archive = PUBLIC / manifest["filename"]
    if record_path(version).exists():
        prior = recorded(version)
        if prior["manifest"] != manifest or prior["git_commit"] != commit:
            raise ValueError("Version already published with different archive or commit")
    elif archive.exists():
        verify(manifest, archive.read_bytes())
    if (PUBLIC / "manifest.json").exists():
        current = distribute._manifest(PUBLIC)
        if version_key(version) < version_key(current["version"]):
            raise ValueError("Use rollback for older versions")
        if version == current["version"] and manifest != current:
            raise ValueError("Version conflicts with active manifest")
    if any(version_key(p.stem) > version_key(version) for p in (PUBLIC / "history").glob("*.json")):
        raise ValueError("Version is older than release history")


def save_candidate(manifest, commit, data, *, git_tag=None):
    verify(manifest, data)
    check_candidate(manifest, commit)
    archive = PUBLIC / manifest["filename"]
    if not archive.exists():
        build_release._atomic_write(archive, data)
    path = record_path(manifest["version"])
    if not path.exists():
        record = {"manifest": manifest, "git_commit": commit, "git_tag": git_tag,
                  "built_at": datetime.now(timezone.utc).isoformat()}
        build_release._atomic_write(path, encode(record))


def install_checked(url, manifest, prefix, bin_dir, commit):
    _, launcher = install.install(url, prefix, bin_dir, expected=manifest, direct=True)
    version, digest = manifest["version"], manifest["sha256"]
    release = prefix / "releases" / f"{version}-{digest[:16]}"
    if launcher.read_text() != install.launcher_text(release):
        raise ValueError("Unexpected launcher target")
    command = [str(launcher), "--version"]
    if commit:
        command.append("--verbose")
    output = subprocess.check_output(command, cwd=prefix, text=True, timeout=30).splitlines()
    if output[0] != f"MiniAgent {version}":
        raise ValueError("Installed version mismatch")
    if commit and (f"Commit: {commit}" not in output or f"SHA-256: {digest}" not in output):
        raise ValueError("Installed build mismatch")


def smoke_test(directory, manifest, commit):
    with tempfile.TemporaryDirectory() as tmp, distribute.create_server(directory, port=0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            install_checked(f"http://127.0.0.1:{server.server_port}", manifest, Path(tmp), Path(tmp) / "bin", commit)
        finally:
            server.shutdown()


def verify_source(manifest):
    actual = install.release_manifest(install.download(SOURCE + "/manifest.json", 16384, direct=True))
    if actual != manifest:
        raise ValueError("Distribution service returned another manifest")
    verify(manifest, install.download(SOURCE + "/" + manifest["filename"], manifest["size"], direct=True))


def activate(manifest, commit, prefix, bin_dir, *, extra_checks=False):
    target = PUBLIC / "manifest.json"
    previous = target.read_bytes() if target.exists() else None
    launcher = bin_dir / "miniagent"
    if launcher.is_symlink():
        raise ValueError("Refusing a linked launcher")
    with tempfile.TemporaryDirectory(dir=bin_dir) as tmp:
        shortcut = bin_dir / 'ma'
        shortcut_backup = Path(tmp) / 'ma'
        if install.managed_launcher(shortcut):
            shutil.copy2(shortcut, shortcut_backup)
        backup = Path(tmp) / "launcher"
        if launcher.exists():
            shutil.copy2(launcher, backup)
        try:
            build_release._atomic_write(target, encode(manifest))
            if extra_checks:
                verify_source(manifest)
                install_checked(SOURCE, manifest, prefix, bin_dir, commit)
            else:
                install.install(SOURCE, prefix, bin_dir, expected=manifest, direct=True)
        except BaseException:
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                build_release._atomic_write(target, previous)
            if backup.exists():
                os.replace(backup, launcher)
            elif launcher.exists() and install.LAUNCHER_MARKER in launcher.read_text():
                launcher.unlink()
            if shortcut_backup.exists():
                os.replace(shortcut_backup, shortcut)
            elif install.managed_launcher(shortcut):
                shortcut.unlink()
            raise


def check_sources(commit):
    # Ignore rules and assume-unchanged flags must not hide extra or edited inputs.
    tracked = {}
    for row in git("ls-tree", "-r", commit, "--", "LICENSE", "agent.py", "miniagent", "scripts/install.py").splitlines():
        metadata, name = row.split("\t", 1)
        tracked[name] = metadata.split()[-1]
    for name, data in build_release._source_files().items():
        blob = b"blob %d\0" % len(data) + data
        if tracked.get(name) != hashlib.sha1(blob, usedforsecurity=False).hexdigest():
            raise ValueError(f"Release input differs from Git: {name}")


def publish(version, *, extra_checks=False):
    commit = preflight(version)
    check_sources(commit)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        manifest = build_release.build_release(stage, commit=commit)
        if manifest["version"] != version:
            raise ValueError("Unexpected build version")
        tag = "v" + version
        tagged = git("tag", "--list", tag)
        if tagged and git("tag", "-l", tag, "--format=%(contents:subject)") != tag_message(manifest):
            raise ValueError("Release conflicts with tagged archive digest")
        check_candidate(manifest, commit)
        if extra_checks:
            smoke_test(stage, manifest, commit)
        if preflight(version) != commit:
            raise ValueError("Source changed during build")
        check_sources(commit)
        save_candidate(manifest, commit, (stage / manifest["filename"]).read_bytes(),
                       git_tag=tag if tagged else None)
    return manifest, commit


def tag_message(manifest):
    return f"MiniAgent {manifest['version']} SHA-256 {manifest['sha256']}"


def tag_release(manifest, commit):
    version = manifest["version"]
    tag = "v" + version
    if not git("tag", "--list", tag):
        git("tag", "-a", tag, commit, "-m", tag_message(manifest))
    record = recorded(version)
    if record.get("git_tag") != tag:
        record["git_tag"] = tag
        build_release._atomic_write(record_path(version), encode(record))


def main(argv=None):
    import fcntl
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("deploy", "release", "rollback"))
    parser.add_argument("--verify", action="store_true", help="also trial-install and verify the live build")
    args = parser.parse_args(argv)
    version = os.environ.get("VERSION", "")
    if args.action == "deploy":
        source = build_release.source_version()
        if version and version != source:
            parser.error(f"VERSION must match source version {source}")
        version = source
    version_key(version)
    (PUBLIC / "history").mkdir(parents=True, exist_ok=True)
    bin_dir = Path.home() / ".local/bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    with (PUBLIC / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action != "rollback":
            manifest, commit = publish(version, extra_checks=args.verify)
        else:
            record = recorded(version)
            manifest, commit = record["manifest"], record["git_commit"]
            if version_key(version) > version_key(distribute._manifest(PUBLIC)["version"]):
                raise ValueError("Use release to upgrade")
        activate(manifest, commit, install.default_prefix(), bin_dir,
                 extra_checks=args.verify or args.action == "rollback")
        if args.action == "release":
            tag_release(manifest, commit)
        print(f"Active MiniAgent {version} SHA-256 {manifest['sha256']}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Deployment failed: {error}") from error
