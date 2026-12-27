"""Compact and expanded tool transcripts; callers redact and sanitize every value first."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from .activity import command_times
from .budget import ALL_EDIT_TOOLS
from .tables import clip_middle as _clip


def terminal_text(value):
    value = re.sub(r'\x1b\][^\x07]*(?:\x07|\x1b\\)', '', str(value))
    value = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', value)
    return ''.join(c for c in value if c in '\n\t' or ord(c) >= 32 and not 127 <= ord(c) <= 159)


@dataclass
class ToolRecord:
    name: str
    args: dict
    result: dict | None = None
    review: str | None = None
    live_status: dict | None = None
    status_provider: object = None
    latest_result: dict | None = None
    compact_hidden: bool = False
    linked_poll: bool = False
    poll_source: dict | None = None
    call_id: str | None = None
    preview_arguments: str = ""
    interrupted: bool = False
    streaming: bool = False
    result_tokens: int | None = None
    poll_tokens: int = 0
    group: int = 0
    elapsed: float | None = None
    expanded: bool = False
    awaiting_approval: bool = False
    round_number: int | None = None
    started_ms: int | None = None
    parallel: bool = False
    fold: object = None

    def link_poll(self, jobs):
        if self.name == "poll_command":
            job_id = self.args.get("job_id")
            original = jobs.get(job_id) if isinstance(job_id, str) else None
            self.poll_source = original.args if original else None

    def is_wait_only(self):
        return (self.name == "poll_command" and 'find' not in self.args and self.args.get("wait") in (None, "completion")
                and self.args.get("offset") is None and self.args.get("output_mode") is None
                and self.args.get("wait_ms") != 0 and self.args.get("wait_for_completion") is not False)

    def timing(self, message):
        if type(message.get('started_ms')) is int:
            self.started_ms = message['started_ms']
        if type(message.get('tool_ms')) is int:
            self.elapsed = message['tool_ms'] / 1000
        self.parallel = message.get('parallel') is True


def tool_arguments(arguments):
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return {"raw_arguments": arguments}
    return arguments if isinstance(arguments, dict) else {"arguments": arguments}


_PARTIAL_PATH = re.compile(r'"path"\s*:\s*("(?:[^"\\]|\\.)*")')


def preview_args(name, arguments):
    """Extract display metadata from a cumulative JSON stream. Never used for execution."""
    try:
        parsed = json.loads(arguments)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        match = _PARTIAL_PATH.search(arguments) if name in {"write_file", "edit_file"} else None
    if not match:
        return {}
    try:
        path = json.loads(match[1])
    except ValueError:
        return {}
    return {"path": path} if isinstance(path, str) and path else {}


def _short(value, limit=160):
    return _clip(" ".join(str(value).splitlines()), limit)


_DIAGNOSTIC = re.compile(
    r"\b(?:fail(?:ed|ure)?|\w*error|\w*exception|fatal|panic|denied|not found)\b"
    r"|错误|失败|异常|拒绝|找不到", re.I)
_LOCATION = re.compile(r'File ".+", line \d+|:\d+(?::\d+)?:?\s|^\s*--> ')


def _failure_lines(lines):
    indices = [i for i, line in enumerate(lines) if line.strip()]
    errors = [i for i in indices if _DIAGNOSTIC.search(lines[i])]
    locations = [i for i in indices if _LOCATION.search(lines[i])]
    candidates = errors + locations
    if candidates:
        context = [j for i in candidates for j in (i - 1, i + 1) if 0 <= j < len(lines)]
        candidates = errors[-3:] + locations[-1:] + errors[:-3][::-1] + context + indices
    else:
        candidates = indices[:2] + indices[-2:]
    chosen = {}
    for i in candidates:
        if lines[i].strip():
            chosen.setdefault(lines[i], i)
        if len(chosen) == 4:
            break
    return [lines[i] for i in sorted(chosen.values())]


def _diff_style(line):
    if line.startswith(("--- ", "+++ ", "@@", "diff --git ")):
        return "class:diff.header"
    if line.startswith("+"):
        return "class:diff.add"
    if line.startswith("-"):
        return "class:diff.remove"
    return "class:tool.muted"


def _diff_counts(diff):
    lines = diff.splitlines()
    added = sum(line.startswith("+") and not line.startswith("+++ ") for line in lines)
    removed = sum(line.startswith("-") and not line.startswith("--- ") for line in lines)
    return added, removed


def _edit_paths(record):
    result = record.result or {}
    paths = [item.get("path", "?") if isinstance(item, dict) else str(item)
             for item in result.get("files", [])]
    if not paths:
        paths = [line.removeprefix("*** Update File: ").removeprefix("+++ b/").split("\t", 1)[0]
                 for line in str(record.args.get("patch", "")).splitlines()
                 if line.startswith(("+++ b/", "*** Update File: "))]
    return ", ".join(paths) or str(result.get("path", record.args.get("path", "files")))


def _search_heading(name, args, result, path):
    field, label, noun = {
        "search_text": ("matches", "Regex" if args.get("regex") else "Search", "matches"),
        "find_files": ("files", "Find", "files"),
        "list_directory": ("entries", "List", "entries"),
    }[name]
    if name == "search_text" and args.get("files_only"):
        field, noun = "files", "files"
    query = " | ".join(map(str, args["queries"])) if isinstance(args.get("queries"), list) else args.get("query", args.get("pattern", "*"))
    title = label if name == "list_directory" else f"{label} {_short(query)} in"
    engine = result.get("engine") if name in {"search_text", "find_files"} else None
    tag = f" · {engine}" if engine in {"rg", "py"} else ""
    suffix = f"{tag} · {len(result.get(field, []))} {noun} returned" if result.get("ok") else ""
    return title, _short(path), suffix


def _heading(record, width):
    args, result = record.args, record.result or {}
    path = result.get("path", args.get("path", "."))
    name = record.name
    if record.streaming and not args:
        return _short(name), "", ""
    if name in {"search_corpus", "read_document"}:
        count = len(result.get("results", []))
        return "Corpus", _short(str(args.get("corpus", "")) + " " + str(args.get("query", ""))), (
            f" · {result.get('mode', 'read')} · {count} 个片段" if result.get("ok") else "")
    if name in {"web_search", "web_fetch"}:
        return _web_heading(name, args, result)
    if name == "read_file":
        return _read_heading(args, result, path)
    if name in {"search_text", "find_files", "list_directory"}:
        return _search_heading(name, args, result, path)
    return _action_heading(record, width, path)


def _web_heading(name, args, result):
    if name == "web_search":
        if "native_label" in result:
            return result["native_label"], _short(args.get("query", "")), result["native_detail"]
        count = len(result.get("results", []))
        engine = {"bing": "Bing", "exa": "Exa", "google": "Google", "native": "厂商"}.get(result.get("provider"), "")
        if not result.get("ok"):
            suffix = ""
        elif not count and result.get("provider") == "native":
            suffix = " · 来源信息不可用"
        else:
            suffix = f" · {count} 条结果"
        return "Web search" + (f" · {engine}" if engine else ""), _short(args.get("query", "")), suffix
    count = len(result.get("content", ""))
    return "Fetch", _short(result.get("url", args.get("url", ""))), f" · {count} chars" if result.get("ok") else ""


def _read_heading(args, result, path):
    title = ""
    if result.get("ok"):
        lines = str(result.get("content", "")).splitlines()
        start = result.get("offset", args.get("offset", 1))
        title += f" · lines {start}–{start + len(lines) - 1}" if lines else " · empty"
        if "total_lines" in result:
            title += f" / {result['total_lines']}"
    return "Read", _short(path), title


def _view_image_heading(path, result):
    if not result.get("ok"):
        return "Image", _short(path), ""
    dims = f"{result['width']}×{result['height']}" if result.get("width") and result.get("height") else ""
    fmt = str(result.get("mime", "")).removeprefix("image/")
    bits = [bit for bit in (dims, fmt, result.get("detail", "")) if bit]
    return "Image", _short(path), (" · " + " · ".join(bits)) if bits else ""


def _edit_heading(record, name, args, result):
    title = ""
    diff = record.review or result.get("diff") or args.get("patch", "")
    if diff:
        added, removed = _diff_counts(diff)
        prefix = "计划 " if name in {"apply_patch", "repair_patch"} and not result.get("ok") else ""
        title += f" · {prefix}+{added} −{removed}"
    if result.get("files_modified") is False:
        title += " · 未写入"
    if result.get("changed") is False:
        title += " · no changes"
    label = "Write" if name == "write_file" else "Create" if name == "create_file" else "Edit"
    return label, _short(_edit_paths(record)), title


def _action_heading(record, width, path):
    name, args, result = record.name, record.args, record.result or {}
    if name == "update_goal":
        state = {"active": "进度", "complete": "提交验收", "blocked": "报告阻碍"}
        return "目标", state.get(str(args.get("status")), ""), ""
    if name == "update_plan":
        progress = f" · {result.get('completed')}/{result.get('total')}" if result.get("ok") else ""
        return "任务计划", "", progress
    if name == "view_image":
        return _view_image_heading(path, result)
    if name == "list_symbols":
        suffix = f" · {len(result.get('symbols', []))} returned" if result.get("ok") else ""
        return "Symbols", _short(path), suffix
    if name in ALL_EDIT_TOOLS:
        return _edit_heading(record, name, args, result)
    if name == "run_command":
        command = _short(args.get("command", ""), max(12, width - 24))
        if isinstance(args.get('then'), list):
            return f"Run ×{1 + len(args['then'])}", '', ' ' + command
        return "Run [root]" if args.get("sudo") else "Run", "", " " + command if command else ""
    if name == "poll_command":
        return _poll_heading(record, width)
    if name == "cancel_command":
        return "Cancel", "", " " + _short(args.get("job_id", ""))
    return _short(name), "", ""


def _poll_heading(record, width):
    source = record.poll_source or {}
    target = source.get("command") or record.args.get("job_id", "")
    args = record.args
    if (record.call_id or "").startswith("runtime_"):
        label = "自动收集任务结果"
    elif args.get('find'):
        label = '查找日志 ' + _short(args['find'], 24)
    elif record.is_wait_only():
        label = "检查已有任务" if (record.result or {}).get("complete") else "等待已有任务"
    else:
        label = "检查已有任务" if args.get("wait") == "immediate" or args.get("wait_ms") == 0 else "查看任务输出"
    cwd = source.get("cwd")
    directory = f" · {_short(cwd, 24)}" if cwd and cwd != "." else ""
    return label, "", " " + _short(target, max(12, width - 38 - len(directory))) + directory


def _limitations(result, name=""):
    if result.get("output_limit_reached"):
        yield "输出达到捕获上限；已保留开头和最新尾部，中间部分未保留。"
    elif result.get("has_more"):
        yield "工具输出已分页；仍有后续输出，可继续 poll_command。"
    elif result.get("output_mode") == "tail" and result.get("truncated"):
        yield "仅显示最新输出；可用页模式查看前面的日志。"
    elif result.get("truncated"):
        if name == "read_file":
            yield "本次仅读取部分文件；剩余内容可继续读取。"
        else:
            yield "工具返回内容已截断；详细模式仅包含本次返回内容。"
    if result.get("scan_truncated"):
        yield "搜索范围达到扫描上限。"
    if result.get("diff_truncated"):
        yield "工具返回的 diff 已截断。"
    if result.get("skipped_files"):
        yield f"跳过 {result['skipped_files']} 个无法读取的文件。"
    if result.get("skipped_directories"):
        yield f"跳过 {result['skipped_directories']} 个无法扫描的目录。"
    if result.get("partial_write"):
        yield "部分文件已写入：" + ", ".join(result.get("applied_files", []))
    if result.get("skipped_range"):
        yield "请求的部分日志已不可用，已跳到下一段保留输出。"


def _block(title, text, *, diff=False, style=""):
    fragments = [("class:tool.muted", f"  {title}\n")]
    for line in str(text).removesuffix("\n").split("\n"):
        fragments.append((_diff_style(line) if diff else style, "    " + line + "\n"))
    return fragments


def _image_details(args, result):
    yield from _block("路径", result.get("path", args.get("path", "")), style="class:path")
    if not result.get("ok"):
        return
    parts = []
    if result.get("width") and result.get("height"):
        dims = f"{result['width']}×{result['height']}"
        if result.get("resized") and result.get("source_width") and result.get("source_height"):
            dims += f"（原图 {result['source_width']}×{result['source_height']}）"
        parts.append(f"尺寸 {dims}")
    for key, fmt in (("mime", "格式 {}"), ("detail", "清晰度 {}"), ("bytes", "大小 {:,} 字节"),
                     ("estimated_tokens", "估算 ~{:,} tokens")):
        if result.get(key):
            parts.append(fmt.format(result[key]))
    if parts:
        yield from _block("图像信息", " · ".join(parts))


def _tool_details(record, result):
    name, args = record.name, record.args
    if name == "view_image":
        yield from _image_details(args, result)
        return
    if name in {"search_corpus", "read_document"}:
        from .rag.documents import citation
        for row in result.get("results", []):
            yield from _block(citation(row), row["text"])
        return
    if name in ("web_search", "web_fetch"):
        yield from _block("联网请求", record.review or args.get("query") or args.get("url", ""))
        if result.get("queries_used"):
            yield from _block("搜索词", "\n".join(str(q) for q in result["queries_used"]))
        if result.get("summary"):
            yield from _block("搜索摘要", result["summary"])
        for row in result.get("results", []):
            title = row.get("title") or row.get("url", "")
            body = row.get("url", "") + ("\n" + row["snippet"] if row.get("snippet") else "")
            yield from _block(title, body)
        if result.get("content"):
            yield from _block(result.get("title") or "网页内容", result["content"])
        return
    yield from _details(record, result)


def _search_details(name, args, result):
    if engine := result.get("engine"):
        yield from _block("检索引擎", "rg (ripgrep)" if engine == "rg" else "Python")
    terms = args.get("queries") or [args.get("query", args.get("pattern", "*"))]
    if isinstance(terms, list):
        yield from _block("搜索词" if name == "search_text" else "匹配模式", "\n".join(map(str, terms)))


def _command_details(record, result):
    name, args = record.name, record.args
    command = (record.poll_source or args).get("command")
    if name in {"run_command", "poll_command"} and isinstance(command, str) and command:
        yield from _block("命令", command)
        if isinstance(args.get('then'), list):
            for index, step in enumerate(args['then'], 2):
                yield from _block(f'步骤 {index}', str(step))
            for index, step in enumerate(result.get('steps', []), 1):
                yield from _block(f'步骤 {index} 结果', str(step.get('error_code') or step.get('status'))
                                  + f" · exit {step.get('exit_code')}")


def _details(record, result):
    name, args = record.name, record.args
    yield from _command_details(record, result)
    if name in {"search_text", "find_files"}:
        yield from _search_details(name, args, result)
    if name in {"read_file", "search_text", "find_files", "list_directory", "list_symbols"}:
        yield from _block("路径", result.get("path", args.get("path", ".")), style="class:path")
    if name in ALL_EDIT_TOOLS:
        yield from _block("路径", _edit_paths(record), style="class:path")
    for key, label in (("content", "文件内容" if name == "read_file" else "内容"),
                       ("output", "输出"), ("output_tail", "最新输出尾部（与前部不连续）")):
        if isinstance(result.get(key), str) and result[key]:
            yield from _block(label, result[key])
    for key, label in (("entries", "目录内容"), ("files", "文件列表"),
                       ("matches", "搜索结果"), ("symbols", "符号列表")):
        if not isinstance(result.get(key), list) or (key == "files" and name in ALL_EDIT_TOOLS):
            continue
        yield "class:tool.muted", f"  {label}\n"
        if not result[key]:
            yield "class:tool.muted", "    （无结果）\n"
        for item in result[key]:
            if isinstance(item, str):
                yield "class:path", f"    {item}\n"
            elif key == "entries" and isinstance(item, dict) and "path" in item:
                yield "class:path", f"    {item['path']}" + ("/\n" if item.get("type") == "directory" else "\n")
            elif key == "matches" and isinstance(item, dict) and "path" in item:
                yield "class:path", f"    {item['path']}"
                yield "class:tool.muted", f":{item.get('line', '?')}  "
                yield "", str(item.get("text", ""))
                yield "class:tool.muted", "（行已截断）\n" if item.get("line_truncated") else "\n"
                for row in item.get("context", []) or []:
                    if not isinstance(row, dict):
                        continue
                    yield "class:tool.muted", f"      {row.get('line', '?')}: "
                    yield "", f"{row.get('text', '')}\n"
            elif key == "symbols" and isinstance(item, (list, tuple)) and len(item) == 4:
                symbol, kind, start, end = item
                label = {"class": "类", "function": "函数", "struct": "结构体",
                         "union": "联合体", "enum": "枚举", "typedef": "类型别名", "macro": "宏"}.get(kind, kind)
                yield "", f"    {symbol}"
                yield "class:tool.muted", f" · {label} · {start}–{end} 行\n"
    diff = record.review or result.get("diff") or (args.get("patch") if name in {"apply_patch", "repair_patch"} else None)
    if diff:
        yield from _block("变更预览" if record.review else "变更", diff, diff=True)


def _status(record, failed, running, result):
    if "native_label" in result:
        return {True: "已完成", False: "失败", None: "状态未知"}[result.get("ok")]
    if record.interrupted:
        return "已中断"
    if result.get("denied") or result.get("declined"):
        return "已拒绝"
    if result.get("status") in {"timed_out", "cancelled"}:
        return {"timed_out": "超时", "cancelled": "已取消"}[result["status"]]
    if record.streaming:
        return "生成中"
    if record.name in {"apply_patch", "repair_patch"}:
        if record.awaiting_approval:
            return "等待审批"
        if running and not record.review:
            return "预检查中"
        if failed and result.get("files_modified") is False:
            return "预检查失败"
    return "失败" if failed else "执行中" if running else "完成"


def _tool_heading(record, width, state, failed, running, result):
    action, path, suffix = _heading(record, width)
    fragments = [(f"class:tool.{state}", "• "), ("class:tool.command", action)]
    if path:
        fragments.extend([("", " "), ("class:path", _clip(path, max(12, width - 24)))])
    if suffix:
        fragments.append(("" if record.name == "run_command" else "class:tool.muted", suffix))
    status = _status(record, failed, running, result)
    if not result.get("citation_only"):
        fragments.append((f"class:tool.{state}", f" · {status}"))
    return fragments


def _execution_info(record, result, running, detailed, state):
    fragments = []
    if running and record.name == "run_command" and result.get("job_id"):
        fragments.append(("class:tool.muted", f" · {result['job_id']}"))
    if result.get("exit_code") is not None:
        fragments.append((f"class:tool.{state}", f" · exit {result['exit_code']}"))
    elapsed = result.get("elapsed", record.elapsed)
    if elapsed is not None:
        duration = f"{elapsed:.2f}" if type(elapsed) in (int, float) else str(elapsed)
        fragments.append(("class:tool.muted", f" · {duration}s"))
    if record.result_tokens is not None:
        polls = 0 if detailed else record.poll_tokens
        label = "含后续工具结果" if polls else "结果"
        fragments.append(("class:tool.muted", f" · {label} ≈{record.result_tokens + polls:,} tokens"))
    fragments.extend(("class:tool.muted", " · " + text) for text in command_times(result, running, detailed))
    return fragments


def _directory(record, result, detailed):
    cwd = str(result.get("cwd", (record.poll_source or record.args).get("cwd", ".")))
    command = record.name in {"run_command", "poll_command", "cancel_command"}
    if not detailed and command and record.args.get("cwd") not in (None, "", "."):
        return [("class:tool.muted", f" · {_short(record.args['cwd'], 32)}")]
    if command and not record.streaming and detailed:
        return [("class:tool.muted", f"\n  工作目录: {cwd}")]
    return []


def _visible_lines(lines, failed, width, interactive):
    fragments = []
    visible = lines[-3:]
    if failed:
        visible = [line for line in _failure_lines(lines) if line not in visible] + visible
    omitted = len(lines) - len(visible)
    style = "class:tool.error" if failed else "class:tool.muted"
    clipped = [_short(line, max(8, width - 4)) for line in visible]
    if omitted or clipped != visible:
        label = f"{omitted} 行" if omitted else "长行"
        if interactive:
            fragments.append(("class:fold", f" · {label}已折叠"))
        else:
            fragments.append(("class:fold", f"  ▸ {label}已折叠（启动时加 --verbose 查看详情）\n"))
    for line in clipped:
        fragments.append((style, "  │ " + line + "\n"))
    return fragments


def _output_preview(result, failed, generic_exit, width, interactive):
    fragments = []
    if result.get("output") or result.get("output_tail"):
        if result.get("output_tail"):
            fragments.append(("class:tool.muted", "  输出含首尾两段（分页不连续）\n"))
        lines = str(result.get("output") or "").splitlines()
        lines.extend(str(result.get("output_tail") or "").splitlines())
        fragments.extend(_visible_lines(lines, failed, width, interactive))
    elif failed and result.get("exit_code") is not None and (generic_exit or not result.get("error")):
        fragments.append(("class:tool.muted", "  （无输出）\n"))
    return fragments


def _tool_state(record, detailed):
    latest = {} if detailed else (record.latest_result or {})
    result = {**(record.result or {}), **latest, **(record.live_status or {})}
    failed = record.interrupted or result.get("ok") is False or result.get("exit_code") not in (None, 0)
    running = record.streaming or not failed and (
        (record.result is None and not record.live_status) or result.get("status") == "running")
    state = "error" if failed else "running" if running else "success"
    if "native_label" in result and result.get("ok") is None:
        state = "muted"
    return result, failed, running, state


def _file_preview(record, result, width, interactive):
    if not interactive:
        return []
    if record.name not in {"read_file", "search_text", "find_files", "list_directory", "list_symbols"}:
        return []
    if record.name == "read_file":
        lines = str(result.get("content") or "").splitlines()
    else:
        lines = []
        items = next((result[k] for k in ("matches", "files", "entries", "symbols") if result.get(k)), [])
        for item in items:
            if isinstance(item, str):
                lines.append(item)
            elif isinstance(item, dict) and "path" in item:
                suffix = f":{item['line']}  {item.get('text', '')}" if "line" in item else ""
                lines.append(str(item["path"]) + suffix)
            elif isinstance(item, (list, tuple)) and len(item) == 4:
                lines.append(f"{item[0]} · {item[2]}–{item[3]} 行")
    return _visible_lines(lines, False, width, True)


def _web_preview(record, result, width, interactive):
    if not interactive or record.name not in {"web_search", "web_fetch"} or not result.get("ok", "native_label" in result):
        return []
    if record.name == "web_fetch":
        lines = str(result.get("content") or "").splitlines()
    else:
        lines = []
        if result.get("summary"):
            lines.extend(str(result["summary"]).splitlines())
        for row in result.get("results", []):
            title = str(row.get("title") or "").strip()
            url = str(row.get("url") or "").strip()
            lines.append(f"{title} · {url}" if title and url and title != url else title or url)
    return _visible_lines(lines, False, width, True) if lines else []


SEARCH_PROGRESS = "模型正在使用厂商自带搜索"


def search_note_record(notes, group=0) -> ToolRecord | None:
    """Build a collapsible web_search ToolRecord from native search_notes metadata."""
    if not notes:
        return None
    query, results = "", []
    for note in notes:
        if note.startswith("模型调用了厂商自带搜索"):
            query = note.partition(" · ")[2].strip()
        elif note.startswith("来源 · "):
            rest = note[len("来源 · "):].strip()
            title, _, url = rest.rpartition(" ")
            if url.startswith(("https://", "http://")):
                results.append({"title": title.strip() or url, "url": url, "snippet": ""})
            elif rest:
                results.append({"title": rest, "url": rest, "snippet": ""})
    detail = f"{len(results)} 条结果" if results else "来源信息不可用"
    return ToolRecord(
        "web_search",
        {"query": query},
        {"provider": "native", "queries_used": [query] if query else [], "results": results,
         "native_label": "Web search · 厂商 · 历史摘要", "native_detail": " · " + detail},
        group=group,
    )


def _edit_failure_info(result, detailed):
    for item in result.get("failed_edits", ()):
        where = item.get("near_line") or item.get("candidate_lines", "")
        yield "class:tool.error", f"  {result.get('path', '')} · edits[{item['edit_index']}] · {item['reason']} {where}\n"
    for key, label in (("expected", "预期原文"), ("actual", "附近原文")):
        if detailed and key in result:
            yield from _block(label, repr(result[key]))


def _patch_info(record, result, detailed):
    if record.name == "edit_file" and result.get("ok") is False:
        yield from _edit_failure_info(result, detailed)
        return
    if record.name not in {"apply_patch", "repair_patch"}:
        return
    for item in result.get("failed_hunks", ()):
        where = item.get("near_line") or item.get("candidate_lines", "")
        yield "class:tool.error", f"  {item['path']} · 块 {item['hunk']} · {item['reason']} {where}\n"
        for key, label in (("expected", "预期原文"), ("actual", "附近原文")):
            if detailed and key in item:
                yield from _block(label, repr(item[key]))
    if result.get("diagnostics_truncated"):
        yield "class:tool.muted", f"  共 {result['failed_count']} 个失败块，仅显示前 5 个。\n"


def _plan_body(args, width, detailed):
    labels = {"pending": "待办", "in_progress": "进行中", "completed": "完成"}
    if args.get("explanation"):
        yield from _block("说明", terminal_text(args["explanation"]))
    plan = args.get("plan")
    if not isinstance(plan, list):
        return
    for item in plan:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status"))
        text = " ".join(terminal_text(item.get("step", "")).split())
        if not detailed:
            text = _clip(text, max(8, width - 12))
        style = "class:tool.command" if status == "in_progress" else "class:tool.muted"
        yield style, f"  {labels.get(status, '?')}  {text}\n"


def _tool_content(record, result, detailed, failed, width, interactive, generic_exit):
    if record.name == "update_goal" and result.get("ok"):
        text = terminal_text(record.args.get("evidence", ""))
        if detailed:
            yield from _block("模型记录", text)
        else:
            yield "class:tool.muted", "  " + _clip(" ".join(text.split()), max(8, width - 4)) + "\n"
    elif record.name == "update_plan" and result.get("ok"):
        yield from _plan_body(record.args, width, detailed)
    elif detailed:
        if record.preview_arguments:
            yield from _block("已接收参数", record.preview_arguments)
        if not record.streaming:
            if record.call_id:
                parallel = ' · 并行' if record.parallel else ''
                yield 'class:tool.muted', f'  ID: {record.call_id}{parallel}\n'
            yield from _tool_details(record, result)
    else:
        yield from _file_preview(record, result, width, interactive)
        yield from _web_preview(record, result, width, interactive)
        yield from _output_preview(result, failed, generic_exit, width, interactive)


def _tool_body(record, result, detailed, failed, width, interactive):
    fragments = []
    generic_exit = result.get("error_code") == "COMMAND_FAILED" and result.get("exit_code") is not None
    fragments.extend(_patch_info(record, result, detailed))
    if result.get("error") and (detailed or not generic_exit):
        error = result["error"] if detailed else _short(result["error"], max(8, width - 4))
        fragments.extend(_block("错误", error, style="class:tool.error"))
    fragments.extend(_tool_content(record, result, detailed, failed, width, interactive, generic_exit))
    hint = result.get("guidance") or result.get("next_action")
    if hint and (detailed or not generic_exit):
        fragments.extend(_block("提示", hint))
    return fragments


def poll_summary(record, width):
    """Show the poll outcome when the original command already displays its output."""
    result, failed, running, state = _tool_state(record, False)
    yield from _tool_heading(record, width, state, failed, running, result)
    if result.get("exit_code") is not None:
        yield f"class:tool.{state}", f" · exit {result['exit_code']}"
    yield "", "\n"


def tool_fragments(record: ToolRecord, detailed=False, *, width=100, interactive=True) -> list[tuple[str, str]]:
    """Render one stored tool call; never redact, mutate, or discard its data."""
    result, failed, running, state = _tool_state(record, detailed)
    fragments = _tool_heading(record, width, state, failed, running, result)
    fragments.extend(_execution_info(record, result, running, detailed, state))
    body = _tool_body(record, result, detailed, failed, width, interactive)
    fragments.extend(_directory(record, result, detailed))
    if interactive and not detailed:
        fragments.extend(part for part in body if part[0] == "class:fold")
        body = [part for part in body if part[0] != "class:fold"]
    fragments.append(("", "\n"))
    fragments.extend(body)
    for notice in _limitations(result, record.name):
        fragments.append(("class:tool.muted", "  " + notice + "\n"))
    return fragments
