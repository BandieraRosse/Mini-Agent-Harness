"""Selection over append-only archive positions. Ranges use original line numbers."""
import json
from dataclasses import dataclass
from collections import Counter

from .history_preview import description, line_source, message_kind
from .prompts import instruction
from .budget import estimate_tokens, history_tokens, model_observation, usage_counts


@dataclass(frozen=True)
class Budgets:
    target: int = 20000
    regular: int = 25000
    emergency: int = 40000
    user_review: int = 1000
    index: int = 4000
    preview: int = 32
    summary_target_chars: int = 2400
    summary_chars: int = 4000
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
    return instruction("compact").format(b=b) + "\n"


class CompactionError(ValueError):
    """Local diagnostic safe to persist without model or provider text."""


def failure_details(error, before, response):
    return {
        "reason": str(error) if isinstance(error, CompactionError) else type(error).__name__,
        "before": before,
        "usage": usage_counts(response.get("usage")),
    }


def parse_strategy(response, b):
    calls = response["choices"][0]["message"].get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1 or calls[0]["function"]["name"] != "compact_context":
        raise CompactionError("需要一次 compact_context 调用")
    result = json.loads(calls[0]["function"]["arguments"])
    if not isinstance(result, dict):
        raise CompactionError("压缩参数应为 JSON 对象")
    memory = result.get("summary")
    if not isinstance(memory, str) or not memory.strip():
        raise CompactionError("压缩摘要缺失、为空或类型错误")
    if len(memory) > b.summary_chars:
        raise CompactionError(f"压缩摘要超出上限（{len(memory)} 字符 > {b.summary_chars} 字符）")

    def selection(key):
        value = result.get(key)
        if value is None or value == {}:
            return []
        if not isinstance(value, list):
            raise CompactionError(f"压缩参数 {key} 必须为数组")
        return value

    return memory, selection("compress_users"), selection("keep")


def excerpt(message, ranges):
    if ranges is None:
        return message
    payload, key, text = line_source(message)
    lines = text.splitlines(keepends=True)
    if ranges == [[1, len(lines)]]:
        return message
    selected = "\n".join(f"[lines {a}-{b}]\n" + "".join(lines[a-1:b]) for a, b in ranges)
    if payload is not None:
        payload[key] = selected
        selected = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return {**message, "content": selected}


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


def history_sizes(raw, refs):
    """Resolve names by call ID even when selected groups are in priority order."""
    names = {c["id"]: c["function"]["name"] for i in refs for c in raw[i-1].get("tool_calls", ())}
    return {i: history_tokens(excerpt(raw[i-1], r), names.get(raw[i-1].get("tool_call_id")))
            for i, r in refs.items()}


def history_stats(raw, sizes, user_review):
    stats = {}
    review = []
    for i, size in sizes.items():
        role = raw[i-1]["role"]
        count, tokens = stats.get(role, (0, 0))
        stats[role] = count + 1, tokens + size
        if role == "user" and size > user_review:
            review.append(i)
    return stats, review


def _message_detail(message, name):
    if message["role"] == "tool":
        projected = model_observation(message, name)
        payload, key, text = line_source(projected)
        if payload is None:
            return text
        payload.pop(key)
        tail = payload.pop("output_tail", None)
        parts = [json.dumps(payload, ensure_ascii=False), text]
        if isinstance(tail, str) and tail:
            parts.extend(["…", tail])
        return "\n".join(parts)
    parts = [message.get("content") or message.get("refusal") or ""]
    for call in message.get("tool_calls", ()):
        function = call["function"]
        parts.append(f'{function["name"]} {function["arguments"]}')
    return "\n".join(filter(None, parts))


def history_index(raw, refs, b, *, display=None, sizes=None, details=None):
    rows = []
    names = {}
    for i, ranges in refs.items():
        msg = raw[i-1]
        if msg["role"] != "tool":
            names = {c["id"]: c["function"]["name"] for c in msg.get("tool_calls", ())}
        name = names.get(msg.get("tool_call_id"))
        visible = excerpt(msg, ranges)
        text = preview(description(visible, name), b.preview)
        size = sizes[i] if sizes is not None else history_tokens(visible, name)
        if details is not None:
            details[i] = _message_detail(visible, name)
        if display is not None:
            display.append([i, message_kind(msg, name), size, text])
        lines = len(line_source(msg)[2].splitlines())
        rows.append((f"{i} | {msg['role'][0].upper()} | {size} | {lines} | ", text))
    for cap in (b.preview, b.preview//2, 4, 0):
        index = "\n".join(["ID | TYPE | TOKENS | LINES | PREVIEW",
                         *(base + preview(p, cap) for base, p in rows)])
        if estimate_tokens(index) <= b.index:
            return index
    # Drop padding before giving up on long histories of short messages.
    index = "\n".join(["ID|TYPE|TOKENS|LINES", *(base.replace(" ", "").rstrip("|") for base, _ in rows)])
    if estimate_tokens(index) <= b.index:
        return index
    raise CompactionError(f"索引元数据超过预算（{len(rows)} 条，预算 {b.index} tokens）")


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
        body = line_source(msg)[2]
        if (msg["role"] == "user") != user or (user and history_tokens(excerpt(msg, refs[i])) <= review):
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
            if merged and a <= merged[-1][1] + 1:
                merged[-1][1] = max(z, merged[-1][1])
            else:
                merged.append([a,z])
        valid[i] = None if merged == [[1, len(body.splitlines())]] else merged
    return valid


def _call_groups(raw, refs):
    groups = {}
    group = []
    for i in refs:
        if raw[i-1]["role"] != "tool":
            group = []
        group.append(i)
        groups[i] = group
    return groups


def rebuild(raw, refs, keep, users, recent_limit, b, fits, discarded):
    protected = {i: users.get(i,r) for i,r in refs.items()
                 if raw[i-1]["role"] == "user" and users.get(i,r) != []}
    groups = _call_groups(raw, refs)

    def cost(entries):
        return sum(history_sizes(raw, entries).values())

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
    selected_cost = 0
    exhausted = False
    for i, r in keep.items():
        if i in recent or i in selected:
            continue
        batch = {j: keep.get(j, refs[j]) for j in groups[i]}
        candidate = selected | batch
        size = cost(batch)
        if size > b.keep:
            discarded.append(f"oversized keep {i}")
            continue
        if not exhausted and selected and not fits(protected | recent | batch):
            discarded.append(f"oversized keep {i} at context target")
            continue
        if exhausted or selected_cost + size > b.keep or not fits(protected | recent | candidate):
            exhausted = bool(selected) or exhausted
            discarded.append(f"keep budget {i}")
            continue
        selected = candidate
        selected_cost += size
    while recent and not fits(protected | recent | selected):
        oldest = min(recent)
        for j in groups[oldest]:
            recent.pop(j, None)
        discarded.append(f"recent budget {oldest}")
    view = dict(sorted((protected | recent | selected).items()))
    sources = dict.fromkeys(protected, "用户保护")
    sources.update(dict.fromkeys(recent, "近期消息"))
    sources.update({i: "模型选取" if i in keep else "调用配对" for i in selected})
    return view, sources


def failure_message():
    return {"role": "user", "content": "[Previous context compression failed; partial history follows.]"}


def restore_refs(messages, data, start):
    legacy = not data.get("context_tool_lines")
    check_view(messages, data.get("context_refs", []), start, legacy=legacy)
    if legacy and "context_refs" in data:
        # Old ranges referred to the serialized envelope, not its output.
        for item in data["context_refs"]:
            body = messages[item[0] - 1].get("content") or ""
            if item[1] == [[1, len(body.splitlines())]]:
                item[1] = None
        data["context_tool_lines"] = True


def _check_ranges(ranges, lines):
    end = 0
    if not isinstance(ranges, list) or not ranges:
        raise ValueError("Invalid context ranges")
    for r in ranges:
        if (not isinstance(r, list) or len(r) != 2 or any(type(n) is not int for n in r)
                or not end < r[0] <= r[1] <= lines):
            raise ValueError("Invalid context range")
        end = r[1]


def check_view(raw, refs, boundary, *, legacy=False):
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
            body = (msg.get("content") or "") if legacy else line_source(msg)[2]
            lines = len(body.splitlines())
            _check_ranges(ranges, lines)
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
