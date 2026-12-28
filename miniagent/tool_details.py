"""Expanded tool result blocks, including legacy transcript-only records."""
from .budget import ALL_EDIT_TOOLS


def _diff_style(line):
    if line.startswith(("--- ", "+++ ", "@@", "diff --git ")):
        return "class:diff.header"
    if line.startswith("+"):
        return "class:diff.add"
    if line.startswith("-"):
        return "class:diff.remove"
    return "class:tool.muted"


def _edit_paths(record):
    result = record.result or {}
    paths = [item.get("path", "?") if isinstance(item, dict) else str(item)
             for item in result.get("files", [])]
    if not paths:
        paths = [line.removeprefix("*** Update File: ").removeprefix("+++ b/").split("\t", 1)[0]
                 for line in str(record.args.get("patch", "")).splitlines()
                 if line.startswith(("+++ b/", "*** Update File: "))]
    return ", ".join(paths) or str(result.get("path", record.args.get("path", "files")))


def _block(title, text, *, diff=False, style=""):
    fragments = [("class:tool.muted", f"  {title}\n")]
    for line in str(text).removesuffix("\n").split("\n"):
        fragments.append((_diff_style(line) if diff else style, "    " + line + "\n"))
    return fragments


def _media_details(args, result):
    yield from _block("路径", result.get("path", args.get("path", "")), style="class:path")
    if not result.get("ok"):
        return
    parts = []
    if result.get('sample_rate'):
        parts.extend([f"{result['sample_rate']} Hz", f"{result.get('channels')} 声道"])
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
        yield from _block('音频信息' if result.get('sample_rate') else '图像信息', ' · '.join(parts))


def _tool_details(record, result):
    name, args = record.name, record.args
    if name in ('view_image', 'listen_audio'):
        yield from _media_details(args, result)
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


def _match_row(item):
    yield "class:path", f"    {item['path']}"
    yield "class:tool.muted", f":{item.get('line', '?')}  "
    yield "", str(item.get("text", ""))
    yield "class:tool.muted", "（行已截断）\n" if item.get("line_truncated") else "\n"
    for row in item.get("context", []) or []:
        if not isinstance(row, dict):
            continue
        yield "class:tool.muted", f"      {row.get('line', '?')}: "
        yield "", f"{row.get('text', '')}\n"


def _list_row(key, item):
    if isinstance(item, str):
        yield "class:path", f"    {item}\n"
    elif key == "entries" and isinstance(item, dict) and "path" in item:
        yield "class:path", f"    {item['path']}" + ("/\n" if item.get("type") == "directory" else "\n")
    elif key == "matches" and isinstance(item, dict) and "path" in item:
        yield from _match_row(item)
    elif key == "symbols" and isinstance(item, (list, tuple)) and len(item) == 4:
        symbol, kind, start, end = item
        label = {"class": "类", "function": "函数", "struct": "结构体",
                 "union": "联合体", "enum": "枚举", "typedef": "类型别名", "macro": "宏"}.get(kind, kind)
        yield "", f"    {symbol}"
        yield "class:tool.muted", f" · {label} · {start}–{end} 行\n"


def _list_details(name, result):
    for key, label in (("entries", "目录内容"), ("files", "文件列表"),
                       ("matches", "搜索结果"), ("symbols", "符号列表")):
        if not isinstance(result.get(key), list) or (key == "files" and name in ALL_EDIT_TOOLS):
            continue
        yield "class:tool.muted", f"  {label}\n"
        if not result[key]:
            yield "class:tool.muted", "    （无结果）\n"
        for item in result[key]:
            yield from _list_row(key, item)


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
    yield from _list_details(name, result)
    diff = record.review or result.get("diff") or (args.get("patch") if name in {"apply_patch", "repair_patch"} else None)
    if diff:
        yield from _block("变更预览" if record.review else "变更", diff, diff=True)
