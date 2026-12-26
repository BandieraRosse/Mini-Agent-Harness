"""Explicit, model-free Skill creation, validation and installation."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import sys
import tempfile
from http.client import HTTPException
from urllib.request import HTTPRedirectHandler, build_opener
import zipfile

# The model gets this file's absolute path so source, wheel and portable installs
# use the running interpreter even when miniagent is absent from the shell PATH.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.skills import BUILTINS, NAME, metadata, instructions
from miniagent.skill_resources import unavailable_links

MAX_ARCHIVE = 32 * 1024 * 1024
MAX_SKILL = 16 * 1024 * 1024
MAX_FILES = 512
RECEIPT = ".miniagent-source"
GITHUB = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/tree/([\w.-]+)/([\w./-]+)/?", re.ASCII)


try:
    # Apply Windows device-name rules on every host.
    from ntpath import isreserved as _reserved
except ImportError:  # Python 3.10–3.12
    from pathlib import PureWindowsPath

    def _reserved(name):
        return PureWindowsPath(name).is_reserved()


def _name(name):
    if len(name) > 64 or not re.fullmatch(NAME, name) or _reserved(name):
        raise ValueError("Use 1-64 lowercase letters and digits separated by single hyphens")
    return name


def validate(directory, *, warn=False):
    _name(directory.name)
    metadata(directory)
    body = instructions(directory)
    if warn:
        for path in unavailable_links(directory, body):
            print("Warning: unavailable Skill resource", json.dumps(path, ensure_ascii=False), file=sys.stderr)


def _parts(path):
    parts = path.split("/")
    if len(parts) > 32 or any(
        not part or part.endswith((" ", ".")) or _reserved(part)
        or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part)
        for part in parts
    ):
        raise ValueError("Invalid Skill path")
    return parts


def _local_files(folder, depth=0):
    if depth >= 32:
        raise ValueError("Skill directory nesting exceeds 32 levels")
    for path in folder.iterdir():
        if path.name in {".git", "__pycache__", RECEIPT}:
            continue
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("Linked Skill files are unsupported")
        if path.is_dir():
            yield from _local_files(path, depth + 1)
        elif path.is_file():
            yield path
        else:
            raise ValueError("Expected regular Skill files")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("Unexpected GitHub redirect")


def _download(owner, repo, ref):
    url = f"https://codeload.github.com/{owner}/{repo}/zip/{ref}"
    with build_opener(_NoRedirect()).open(url, timeout=30) as response:
        data = response.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE:
        raise ValueError("GitHub archive exceeds 32 MiB")
    return data


def _github_files(data, path):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for item in archive.infolist():
            _, _, relative = item.orig_filename.partition("/")
            if not relative.startswith(path + "/") or item.is_dir():
                continue
            if stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG):
                raise ValueError("Expected regular GitHub files")
            with archive.open(item) as stream:
                yield relative[len(path) + 1:], stream


def _local_streams(folder):
    for file in _local_files(folder):
        with file.open("rb") as stream:
            yield file.relative_to(folder).as_posix(), stream


def _copy(files, directory):
    remaining = MAX_SKILL
    for count, (relative, stream) in enumerate(files, 1):
        parts = _parts(relative)
        if count > MAX_FILES or any(part.startswith(".") for part in parts):
            raise ValueError("Skill contains hidden files or more than 512 files")
        data = stream.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError("Skill exceeds 16 MiB")
        file = directory.joinpath(*parts)
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as output:
            output.write(data)


def _source(source, root):
    if match := GITHUB.fullmatch(source.rstrip("/")):
        owner, repo, ref, path = match.groups()
        _parts(f"{owner}/{repo}/{ref}/{path}")
        origin = f"https://github.com/{owner}/{repo}/{path}"
        return _name(path.split("/")[-1]), origin, lambda: _github_files(_download(owner, repo, ref), path)
    if "://" in source:
        raise ValueError("Expected a public https://github.com/OWNER/REPO/tree/REF/PATH URL")
    folder = Path(source).expanduser()
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Expected a local Skill directory")
    folder = folder.resolve()
    if root.is_relative_to(folder):
        raise ValueError("Source must not contain the installation root")
    # Avoid embedding a user's absolute home path in shared project files.
    origin = "local:" + hashlib.sha256(str(folder).encode("utf-8")).hexdigest()
    return _name(folder.name), origin, lambda: _local_streams(folder)


def _write(args):
    base = Path.home() if args.personal else args.workspace
    if not base.is_dir():
        raise ValueError("Missing workspace")
    root = base.resolve() / ".agents" / "skills"
    if root.resolve() != root:
        raise ValueError("Linked Skill destination")
    origin = None
    if args.action == "create":
        name = _name(args.name)
    else:
        name, origin, files = _source(args.source, root)
    if name in BUILTINS:
        raise ValueError("Reserved system Skill name")
    target = root / name
    if target.is_symlink() or target.resolve() != target:
        raise ValueError("Linked Skill destination")
    if args.update:
        receipt = target / RECEIPT
        if not receipt.is_file() or receipt.is_symlink() or receipt.stat().st_size > 8192:
            raise ValueError("Update requires a prior install from the same source")
        if receipt.read_text(encoding="utf-8") != origin:
            raise ValueError("Skill source differs from the original installation")
    elif target.exists():
        raise ValueError("Skill already exists. Use install --update for a same-source update")
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".stage-") as staging:
        directory = Path(staging) / name
        directory.mkdir()
        if origin is None:
            header = f"---\nname: {json.dumps(name)}\ndescription: {json.dumps(args.description, ensure_ascii=False)}\n---\n"
            (directory / "SKILL.md").write_text(header + args.body + "\n", encoding="utf-8")
        else:
            _copy(files(), directory)
            (directory / RECEIPT).write_text(origin, encoding="utf-8")
        validate(directory, warn=True)
        backup = None
        if args.update:
            backup = Path(tempfile.mkdtemp(dir=root, prefix=".backup-")) / name
            target.rename(backup)
        try:
            directory.rename(target)
        except BaseException:
            if backup:
                backup.rename(target)
            raise
        if backup:
            print("Backup:", backup)
        print("Skill:", target)


def main(argv):
    parser = argparse.ArgumentParser(prog="miniagent skill", description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="Create a new Skill")
    create.add_argument("name")
    create.add_argument("--description", required=True)
    create.add_argument("--body", required=True)
    create.set_defaults(update=False)
    check = actions.add_parser("validate", help="Check Skill metadata, policy and instructions")
    check.add_argument("directory", type=Path)
    install = actions.add_parser("install", help="Install from a local directory or GitHub tree URL")
    install.add_argument("source")
    install.add_argument("--update", action="store_true", help="Replace a same-source installation, keeping a backup")
    for action in (create, install):
        scope = action.add_mutually_exclusive_group()
        scope.add_argument("-C", "--workspace", type=Path, default=Path.cwd())
        scope.add_argument("--global", dest="personal", action="store_true", help="Use ~/.agents/skills")
    args = parser.parse_args(argv)
    try:
        if args.action == "validate":
            validate(args.directory.resolve(), warn=True)
            print("Valid:", args.directory)
        else:
            _write(args)
    except (ValueError, OSError, RuntimeError, HTTPException, zipfile.BadZipFile) as exc:
        print(f"Skill error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
