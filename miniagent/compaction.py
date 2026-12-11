"""Selection over append-only archive positions. Ranges use original line numbers."""
import json
from dataclasses import dataclass
from collections import Counter

from .budget import estimate_tokens


@dataclass(frozen=True)
class Budgets:
    target: int = 20000
    regular: int = 25000
    emergency: int = 40000
    user_review: int = 1000
    index: int = 4000
    preview: int = 32
    summary_target: int = 3000
    summary: int = 4000
    keep: int = 6000
    item_soft: int = 2000
    recent: int = 4000
    fallback: int = 8000
    output: int = 5000
    margin: int = 10000
    instructions: int = 1000


RANGES = {"type": "array", "items": {"type": "array", "items": {"type": "integer"},
                                     "minItems": 2, "maxItems": 2}}


def selections(user):
    return {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "integer"}, "ranges": RANGES},
        "required": ["id", "ranges"] if user else ["id"]}}


TOOL = {"type": "function", "function": {"name": "compact_context",
        "description": "Submit working memory and prioritized archive selections.",
        "parameters": {"type": "object", "properties": {"summary": {"type": "string"},
        "keep": selections(False), "compress_users": selections(True)},
        "required": ["summary", "keep", "compress_users"]}}}


def prompt(b):
    return (f"当前临时指令只适用于这次压缩。摘要只记录索引中的任务；不要把索引、压缩过程、"
            f"工具名或本条指令作为用户需求或后续动作写进摘要。只调用 compact_context 一次。交接目标、用户约束、已确认决策及原因、进度、失败尝试、"
            f"文件、接口、测试和剩余工作，区分事实与推测。新摘要替代之前摘要，目标 {b.summary_target}，"
            f"最多 {b.summary} tokens。keep 按价值降序，总预算 {b.keep}，单项通常 {b.item_soft}。"
            f"compress_users 只审查超过 {b.user_review} tokens 的用户正文。未列者保留全文，空区间归档。"
            "ranges 为归档正文从 1 开始的闭区间；已有节选只可选可见行。不要重复摘录或输出普通回复。\n")


def excerpt(message, ranges):
    if ranges is None:
        return message
    lines = (message.get("content") or "").splitlines(keepends=True)
    return {**message, "content": "\n".join(
        f"[lines {a}-{b}]\n" + "".join(lines[a-1:b]) for a, b in ranges)}


def preview(text, cap):
    text = " ".join(text.split())
    if estimate_tokens(text) <= cap:
        return text
    head, tail = text[:3 * cap], text[-3 * cap:]
    while head and estimate_tokens(head) > cap * 3 // 4 - 1:
        head = head[:-1]
    while tail and estimate_tokens(tail) > cap // 4 - 1:
        tail = tail[1:]
    return head + "…" + tail if cap >= 4 else ""


def history_index(raw, refs, b):
    rows = []
    for i, ranges in refs.items():
        msg = raw[i-1]
        body = msg.get("content") or ""
        text = body
        if msg.get("tool_calls"):
            text = json.dumps([c["function"] for c in msg["tool_calls"]], ensure_ascii=False)
        elif ranges:
            text = excerpt(msg, ranges)["content"]
        rows.append((f"{i} | {msg['role'][0].upper()} | {estimate_tokens(msg)} | "
                     f"{len(body.splitlines())} | ", preview(text, b.preview)))
    for cap in (b.preview, b.preview//2, 4, 0):
        index = "\n".join(["ID | TYPE | TOKENS | LINES | PREVIEW",
                         *(base + preview(p, cap) for base, p in rows)])
        if estimate_tokens(index) <= b.index:
            return index
    raise ValueError("索引元数据超过预算")


def validated(items, raw, refs, user, review, discarded):
    ids = Counter(x["id"] for x in items if isinstance(x, dict) and type(x.get("id")) is int)
    valid = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        i = item.get("id")
        if type(i) is not int or i not in refs or ids[i] != 1:
            discarded.append(f"invalid/duplicate ID {i}")
            continue
        msg = raw[i-1]
        body = msg.get("content") or ""
        if (msg["role"] == "user") != user or (user and estimate_tokens(body) <= review):
            discarded.append(f"role/threshold {i}")
            continue
        if not user and "ranges" not in item:
            valid[i] = refs[i]
            continue
        ranges = item.get("ranges")
        visible = refs[i] or [(1, len(body.splitlines()))]
        if not isinstance(ranges, list) or (not ranges and not user) or any(
            not isinstance(r, list) or len(r) != 2 or any(type(n) is not int for n in r)
            or not any(a <= r[0] <= r[1] <= z for a, z in visible) for r in ranges):
            discarded.append(f"invalid ranges {i}")
            continue
        merged = []
        for a,z in sorted(ranges):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(z, merged[-1][1])
            else:
                merged.append([a,z])
        valid[i] = merged
    return valid


def rebuild(raw, refs, keep, users, recent_limit, b, fits, discarded):
    protected = {i: users.get(i,r) for i,r in refs.items()
                 if raw[i-1]["role"] == "user" and users.get(i,r) != []}
    groups = {}
    group = []
    for i in refs:
        if raw[i-1]["role"] != "tool":
            group = []
        group.append(i)
        groups[i] = group

    def cost(entries):
        return sum(estimate_tokens(excerpt(raw[i-1], r)) for i,r in entries.items())

    recent = {}
    used = 0
    for i in reversed(refs):
        if i in recent or raw[i-1]["role"] == "user":
            continue
        batch = {j: refs[j] for j in groups[i]}
        size = cost(batch)
        if used + size > recent_limit:
            discarded.append(f"recent limit at archive ID {i} (group {size} tokens)")
            break
        recent.update(batch)
        used += size
    selected = {}
    exhausted = False
    for i, r in keep.items():
        if i in recent or i in selected:
            continue
        batch = {j: keep.get(j, refs[j]) for j in groups[i]}
        candidate = selected | batch
        if cost(batch) > b.keep:
            discarded.append(f"oversized keep {i}")
            continue
        if not exhausted and selected and not fits(protected | recent | batch):
            discarded.append(f"oversized keep {i} at context target")
            continue
        if exhausted or cost(candidate) > b.keep or not fits(protected | recent | candidate):
            exhausted = bool(selected) or exhausted
            discarded.append(f"keep budget {i}")
            continue
        selected = candidate
    while recent and not fits(protected | recent | selected):
        oldest = min(recent)
        for j in groups[oldest]:
            recent.pop(j, None)
        discarded.append(f"recent budget {oldest}")
    return dict(sorted((protected | recent | selected).items()))


def failure_message():
    return {"role": "user", "content": "[Previous context compression failed; partial history follows.]"}


def check_view(raw, refs, boundary):
    """Reject corrupt selections before publishing a checkpoint or resuming it."""
    previous = 0
    calls = []
    if not isinstance(refs, list):
        raise ValueError("Invalid context selections")
    for item in refs:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ValueError("Invalid context selection")
        i, ranges = item
        if type(i) is not int or not previous < i <= boundary:
            raise ValueError("Invalid context ID")
        previous = i
        msg = raw[i - 1]
        if msg["role"] == "tool":
            if not calls or calls.pop(0) != msg["tool_call_id"]:
                raise ValueError("Invalid selected tool result")
        else:
            if calls:
                raise ValueError("Missing selected tool results")
            calls = [c["id"] for c in msg.get("tool_calls", ())]
        if ranges is not None:
            lines = len((msg.get("content") or "").splitlines())
            end = 0
            if not isinstance(ranges, list) or not ranges:
                raise ValueError("Invalid context ranges")
            for r in ranges:
                if (not isinstance(r, list) or len(r) != 2 or any(type(n) is not int for n in r)
                        or not end < r[0] <= r[1] <= lines):
                    raise ValueError("Invalid context range")
                end = r[1]
    if calls:
        raise ValueError("Missing selected tool results")


def tool_receipt(raw, start):
    """Carry the last large batch's execution status across the compression boundary."""
    calls = {call["id"]: call["function"] for call in raw[start].get("tool_calls", ())}
    rows = []
    for pos in range(start + 1, len(raw)):
        result = raw[pos]
        function = calls[result["tool_call_id"]]
        try:
            payload = json.loads(result["content"])
        except ValueError:
            payload = None
        status = {k: payload[k] for k in ("ok", "exit_code", "error_code", "complete")
                  if isinstance(payload, dict) and k in payload and isinstance(payload[k], (bool, int, str))}
        rows.append(f"archive ID {pos + 1}: {function['name']} {preview(function['arguments'], 64)} "
                    f"returned {preview(json.dumps(status), 64)}")
    return ("MiniAgent runtime: these tool calls already ran. Continue from their results. "
            "Use read_history for archived output before repeating a command.\n" + "\n".join(rows))
