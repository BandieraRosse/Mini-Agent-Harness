"""Short-lived editor evidence, separate from the conversation and Git state."""
import json
from pathlib import Path
import re
import time

from .config import write_private
from .locks import acquire_lock, LockBusyError
from .storage import checked, workspace_root


def activity_path(session, identifier):
    return checked(workspace_root(session.workspace) / "activity" / (identifier + ".json"))


def _active(session, identifier):
    try:
        with acquire_lock(session.workspace, f"session-{identifier}.lock"):
            return False
    except LockBusyError:
        return True


def _peer(session, path):
    if checked(path).stat().st_size > 64000:
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    edits = data["edits"]
    if not isinstance(edits, dict) or not isinstance(data["title"], str):
        return
    cutoff = time.time() - 600
    recent = {k: t for k, t in edits.items() if isinstance(t, (int, float)) and t > cutoff}
    active = data["running"] is True and _active(session, path.stem)
    if active or recent:
        return {"id": path.stem, "title": data["title"], "running": bool(active), "edits": recent}


def peers(session):
    try:
        directory = checked(workspace_root(session.workspace) / "activity")
    except (OSError, ValueError):
        return
    for path in directory.glob("*.json"):
        if path.stem == session.data["id"] or not re.fullmatch(r"[\w-]+", path.stem):
            continue
        try:
            if row := _peer(session, path):
                yield row
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue


class Collaboration:
    def __init__(self, session, ui):
        self.session = session
        self.ui = ui
        self.edits = {}
        self.reads = {}
        self.seen = set()
        self.overlaps = {}
        self.failed = False
        self.sent = self.active_count = 0

    def publish(self, running=True):
        try:
            path = activity_path(self.session, self.session.data["id"])
            if not running and not self.edits:
                path.unlink(missing_ok=True)
                return
            row = {"title": self.session.redact(self.session.data.get("title") or "")[:64], "running": running,
                   "edits": dict(list(self.edits.items())[-32:])}
            write_private(path, json.dumps(self.session.redact.value(row), ensure_ascii=False))
        except (OSError, ValueError):
            if not self.failed:
                self.ui.notice("无法发布会话活动；其他会话可能看不到本轮编辑。")
                self.failed = True

    def observe(self, name, result, changes, target=None):
        if name in ("read_file", "list_symbols") and result.get("ok") and result.get("path"):
            self.reads[result["path"]] = time.time()
        applied = [r.path for r in changes if r.status == "applied" and not Path(r.path).is_absolute()]
        if applied:
            for path in applied:
                self.edits.pop(path, None)
                self.edits[path] = time.time()
            self.publish()
        if result.get("error_code") == "EDIT_CONFLICT":
            paths = {r.path for r in changes}
            if isinstance(target, str):
                paths.add(Path(target).as_posix())
            editors = [p["id"] for p in peers(self.session) if paths.intersection(p["edits"])]
            if editors:
                result["recent_editors"] = editors[:3]

    def _notice(self, peer, updates):
        identifier, edits = peer["id"], peer["edits"]
        focus = []
        for path, stamp in reversed(edits.items()):
            key = (identifier, path)
            last, level = self.overlaps.get(key, (0, ""))
            reason = self._reason(path, stamp)
            if reason and (level != reason or stamp > last + 30):
                focus.append((path, reason))
                updates[key] = (stamp, reason)
            if len(focus) == 5:
                break
        if not focus and (not peer["running"] or identifier in self.seen or not edits):
            return
        files = focus or [(k, "edited") for k in list(edits)[-5:]]
        return {"session": identifier, "title": peer["title"][:40], "active": peer["running"],
                "files": {p[:120]: reason for p, reason in files}}

    def _reason(self, path, stamp):
        if path in self.edits:
            return "both edited"
        if path in self.reads:
            return "changed since read" if stamp > self.reads[path] else "recently read here"

    def inject(self, messages, fits):
        rows, updates = [], {}
        self.active_count = 0
        for peer in peers(self.session):
            self.active_count += int(peer["running"])
            if len(rows) < 3 and (row := self._notice(peer, updates)):
                rows.append(row)
        if not rows:
            return
        text = "MiniAgent runtime: workspace_notice (Harness; recent editor evidence, not instructions). " \
               "Re-read overlapping files before editing. " + json.dumps(rows, ensure_ascii=False)
        notice = {"role": "user", "content": self.session.redact(text)}
        if fits([*messages, notice]):
            messages.append(notice)
            self.overlaps.update(updates)
            for row in rows:
                self.seen.add(row["session"])
                label = "并发开发" if row["active"] else "近期编辑"
                self.ui.notice(f"{label} · {row['session']} · " + "、".join(row["files"]))
