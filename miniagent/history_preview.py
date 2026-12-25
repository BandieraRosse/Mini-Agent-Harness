"""Compact, deterministic descriptions of calls and their visible results."""
import json

from .budget import ALL_EDIT_TOOLS, COMMAND_TOOLS, _command_observation
from .presentation import _diff_counts, _failure_lines


def _object(text):
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def line_source(message):
    """Only unpack single-line envelopes, preserving line numbers for plain text."""
    text = message.get("content") or ""
    if message["role"] == "tool" and len(text.splitlines()) == 1:
        result = _object(text)
        for key in ("output", "content"):
            if isinstance(result.get(key), str) and result[key]:
                return result, key, result[key]
    return None, None, text


def _call(function):
    name = function["name"]
    args = _object(function.get("arguments"))
    query = args.get("query") or args.get("pattern") or args.get("queries")
    detail = str(args.get("command") or query or "")
    if "path" in args:
        detail = f'{detail} {args["path"]}'.strip()
    if name == "read_file":
        detail += f' · 从第 {args.get("offset", 1)} 行'
    if name in {"apply_patch", "repair_patch"}:
        paths = [s.removeprefix("+++ b/").removeprefix("*** Update File: ")
                 for s in str(args.get("patch", "")).splitlines()
                 if s.startswith(("+++ b/", "*** Update File: "))]
        detail = ", ".join(paths)
    if name == "read_history":
        detail = f'#{args.get("id")}'
    return f"{name} {detail}".strip()


def _command(result):
    state = "运行中" if result.get("complete") is False else result.get("status", "")
    if not state and result.get("exit_code") is not None:
        state = f'exit {result["exit_code"]}'
    if result.get("job_id"):
        state += f' · 任务 {result["job_id"]}'
    output = result.get("output") or result.get("output_tail")
    if result.get("ok") is False:
        output = result.get("error") or result.get("output_tail") or output or result.get("error_code")
        output = " ".join(_failure_lines(str(output or "").splitlines()))
    return f'{state} · {output or "无输出"}'.strip(" ·")


def _files(result):
    path = result.get("path", "")
    if "total_lines" in result:
        start = result.get("offset", 1)
        content = str(result.get("content", ""))
        if content.startswith("[lines "):
            return f"{path} · {content}"
        count = len(content.splitlines())
        if count and type(start) is int:
            return f"{path} · 第 {start}–{start + count - 1} 行"
        return f"{path} · 空"
    for key, label in (("matches", "处匹配"), ("files", "个文件"), ("entries", "项"), ("symbols", "个符号")):
        if isinstance(result.get(key), list):
            return f'{path} · {len(result[key])} {label}'.strip(" ·")
    return path or result.get("content") or "完成"


def _edit(result):
    files = result.get("files")
    path = f"{len(files)} 个文件" if isinstance(files, list) else result.get("path", "")
    if result.get("changed") is False:
        return f"{path} · 无变化"
    if not result.get("diff"):
        return path or "完成"
    added, removed = _diff_counts(str(result["diff"]))
    suffix = "（部分）" if result.get("diff_truncated") else ""
    return f"{path} · +{added} −{removed}{suffix}"


def message_kind(message, name):
    calls = message.get("tool_calls")
    if calls:
        commands = all(c["function"]["name"] in COMMAND_TOOLS for c in calls)
        return "命令调用" if commands else "工具调用"
    if message["role"] == "tool":
        return "命令结果" if name in COMMAND_TOOLS else "工具结果"
    return {"assistant": "模型回复", "user": "用户", "system": "系统"}.get(message["role"], message["role"])


def description(message, name):
    calls = message.get("tool_calls")
    if calls:
        prefix = f"{len(calls)} 次调用 · " if len(calls) > 1 else ""
        return prefix + " / ".join(_call(c["function"]) for c in calls)
    text = message.get("content") or ""
    if message["role"] != "tool":
        return text
    result = _object(text)
    if not result:
        return text
    return _result_description(name, result)


def _result_description(name, result):
    mark = ("✓ " if result.get("ok") else "✗ ") if "ok" in result else ""
    if name in COMMAND_TOOLS or "complete" in result:
        return ("… " if result.get("complete") is False else mark) + _command(_command_observation(result))
    if result.get("ok") is False:
        return mark + str(result.get("error") or result.get("error_code") or "失败")
    return mark + str(_edit(result) if name in ALL_EDIT_TOOLS else _files(result))
