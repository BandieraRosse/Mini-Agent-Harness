"""User task state is independent of the original text retained in a checkpoint."""
from bisect import bisect_right
from collections import Counter

LABELS = {"active": "进行中", "persistent": "持续有效", "resolved": "已解决",
          "superseded": "已取代", "unknown": "待判断"}
CODES = {"active": "A", "persistent": "P", "resolved": "R", "superseded": "S", "unknown": "?"}
STATE_SCHEMA = {"type": "object", "properties": {
    key: {"type": "array", "items": {"type": "integer"}} for key in LABELS}}


def _updates(value, ids, discarded):
    if value is None:
        return {}, set()
    if not isinstance(value, dict):
        discarded.append("用户状态格式无效")
        return {}, set(ids)
    changes = {}
    conflicts = set()
    for state, items in value.items():
        if state not in LABELS or not isinstance(items, list):
            discarded.append("用户状态分组无效，本轮保留原文")
            return {}, set(ids)
        for i in items:
            if type(i) is not int or i not in ids:
                discarded.append("忽略无效用户状态编号")
            elif i in changes:
                conflicts.add(i)
            else:
                changes[i] = state
    for i in conflicts:
        del changes[i]
        discarded.append(f"#{i} 用户状态重复或冲突")
    return changes, conflicts


def _unfinished(data, ids):
    pinned = set()
    for turn in [data.get("active_turn"), *data.get("paused_turns", [])]:
        if turn and type(turn.get("start")) is int:
            pos = bisect_right(ids, turn["start"])
            if pos < len(ids):
                pinned.add(ids[pos])
    return pinned


class UserHistory:
    def __init__(self, session, sizes, b):
        data = session.data
        self.b = b
        self.sizes = {i: n for i, n in sizes.items() if session.messages[i-1]["role"] == "user"
                      and not (session.messages[i-1].get("content") or "").startswith("MiniAgent runtime: ")}
        ids = list(self.sizes)
        self.total = sum(self.sizes.values())
        self.pressure = sum(self.total > t for t in (b.user_target, b.user_soft, b.user_emergency))
        self.recent = set(ids[-b.user_recent:]) if b.user_recent else set()
        self.pinned = _unfinished(data, ids)
        self.protected = self.pinned.union(ids[-1:])
        self.large = {i for i, n in self.sizes.items() if n > b.user_review}
        self.review = [i for i in ids if i not in self.protected and (i in self.large or i not in self.recent)]
        self._load_states(data)

    def _load_states(self, data):
        previous = data.get("user_states", {})
        self.states = {i: previous.get(str(i), "unknown") for i in self.sizes}
        for i in self.pinned:
            if self.states[i] in ("resolved", "superseded"):
                self.states[i] = "active"
        self.explicit = set()
        self.last_explicit = set(data.get("user_resolved_last", []))
        self.round = data.get("compact_round", 0) + 1

    def describe(self, log):
        level = ("正常", "精简材料", "审查旧问题", "全面审查")[self.pressure]
        recent = sum(self.sizes[i] for i in self.recent)
        log.update(compact_round=self.round - 1, user_messages=len(self.sizes), user_tokens=self.total,
                   user_tokens_before=self.total, user_target=self.b.user_target, user_pressure=level,
                   user_recent=len(self.recent), user_recent_tokens=recent, user_large=len(self.large),
                   user_reviewable=len(self.review))
        large = sorted(self.large - self.protected, key=self.sizes.get, reverse=True)
        targets = "、".join(f"#{i}" for i in large[:8])
        action = (f"重点检查 {targets}。问题已解决的大段日志要同时写入 resolved 和 compress_users，"
                  "提取结论后用空 ranges 归档。\n") if targets else ""
        return (f"用户正文 {self.total} tokens，目标 {self.b.user_target}，压力 {level}。"
                f"最近 {len(self.recent)} 条共 {recent}，参考 {self.b.user_recent_budget}。"
                "按压力依次优先精简已解决的大段材料、已取代要求和已确认完成的旧问题。\n" + action)

    def code(self, i):
        if i not in self.states:
            return ""
        return CODES[self.states[i]] + ("!" if i in self.protected else "+" if i in self.recent else "")

    def apply(self, value, choices, discarded):
        changes, conflicts = _updates(value, self.sizes, discarded)
        for i in self.pinned:
            if changes.get(i) in ("resolved", "superseded"):
                changes.pop(i)
                discarded.append(f"#{i} 任务尚未结束")
        self.states.update(changes)
        self.explicit = {i for i, state in changes.items() if state == "resolved"}
        allowed = {}
        for i, ranges in choices.items():
            if i not in conflicts and self._allowed(i, ranges):
                allowed[i] = ranges
            else:
                discarded.append(f"#{i} 用户保护，未采纳裁剪")
        return allowed

    def _allowed(self, i, ranges):
        state = self.states[i]
        if state in ("active", "persistent"):
            return False
        if i in self.large:
            if state in ("resolved", "superseded"):
                return True
            return bool(ranges) and i not in self.recent and self.pressure > 0
        if state == "superseded":
            return True
        return i in self.explicit and i in self.last_explicit

    def note(self, choices):
        """Refer to retained user messages by position without editing their text."""
        positions = [state for i, state in self.states.items() if choices.get(i) != []]
        closed = []
        for n, state in enumerate(positions, 1):
            if state not in ("resolved", "superseded"):
                continue
            if closed and closed[-1][1] == n - 1:
                closed[-1][1] = n
            else:
                closed.append([n, n])
        if not closed:
            return ""
        return ("下列历史用户原文按顺序计数（跳过运行提示），其中第 "
                + "、".join(str(a) if a == b else f"{a}–{b}" for a, b in closed) + " 条已解决或已取代，仅供参考。\n")

    def checkpoint(self, retained, log, failed):
        kept = self.sizes.keys() & retained.keys()
        after = sum(retained[i] for i in kept)
        log.update(user_tokens_after=after, user_tokens_saved=self.total - after,
                   user_archived=len(self.sizes)-len(kept), user_states=dict(Counter(self.states.values())))
        if failed:
            return {}
        return dict(compact_round=self.round,
                    user_states={str(i): self.states[i] for i in kept if self.states[i] != "unknown"},
                    user_resolved_last=sorted(kept & self.explicit))


def check_user_history(data, messages):
    states = data.get("user_states", {})
    last = data.get("user_resolved_last", [])
    count = data.get("compact_round", 0)
    valid = {str(i) for i, _ in data.get("context_refs", []) if messages[i-1]["role"] == "user"}
    if (type(count) is not int or count < 0 or not isinstance(states, dict)
            or not isinstance(last, list) or not states.keys() <= valid
            or any(not isinstance(s, str) or s not in LABELS for s in states.values())
            or any(type(i) is not int or states.get(str(i)) != "resolved" for i in last)):
        raise ValueError("Invalid user history checkpoint")
