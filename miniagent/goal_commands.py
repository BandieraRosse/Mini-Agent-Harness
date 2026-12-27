"""Terminal entry points for session goals."""

import json
import re

from . import goals
from .panels import Panel


def add_options(parser, positive_int):
    parser.add_argument("--goal", action="store_true",
                        help="Pursue a task until verified or blocked. With --resume alone, resume its goal")
    parser.add_argument("--goal-until", metavar="HH:MM", type=goals.deadline,
                        help="Stop goal work at the next occurrence of this local time")
    parser.add_argument("--goal-tokens", metavar="N", type=positive_int,
                        help="Cumulative input plus output token budget for this goal")
    parser.add_argument("--goal-check", metavar="COMMAND", type=goals.check_command,
                        help="Require this exact final command to exit 0 in the workspace")


def options(args, task):
    return goals.Options(resume=not task, until=args.goal_until, tokens=args.goal_tokens, check=args.goal_check)


def choices(app):
    if app.session.viewer:
        return ("status",)
    if app.ui._busy:
        return ("status", "pause") if goals.active(app.session) else ("status",)
    return ("status", "resume", "clear")


def validate(parser, args):
    if not getattr(args, "goal", False):
        if any(getattr(args, key, None) for key in ("goal_until", "goal_tokens", "goal_check")):
            parser.error("goal options require --goal")
        return
    if any((args.view, args.manager, args.list_sessions, args.list_workspaces, args.list_skills)):
        parser.error("--goal requires a writable task session")
    if not (args.prompt or args.task):
        if not args.resume:
            parser.error("--goal requires a task or --resume")
        if args.image or args.clarify:
            parser.error("resuming a goal cannot start clarification or add attachments")
        if args.goal_check:
            parser.error("resuming a goal retains its original check command")
    if args.goal_tokens and args.goal_tokens > 2**53:
        parser.error("--goal-tokens is too large")


def _read_check(text):
    match = re.match(r"""--check\s+(["'])(.*?)\1(?=\s|$)""", text)
    if not match:
        raise ValueError('验收命令需用引号包裹，例如 /goal --check "python -m unittest discover -s tests -q" 修复问题')
    return goals.check_command(match[2]), text[match.end():].lstrip()


def _limit(key, text):
    if key == "until":
        return goals.deadline(text)
    if text.isascii() and text.isdigit() and 0 < int(text) <= 2**53:
        return int(text)
    raise ValueError("请提供正整数 token 总预算。")


def parse(argument):
    """Only parse leading options. Preserve the user's quotes, newlines and Windows paths."""
    text = argument.strip()
    resume = text.split(maxsplit=1)[:1] == ["resume"]
    if resume:
        text = text[6:].lstrip()
    opts = {}
    while text.startswith("--"):
        parts = text.split(maxsplit=2)
        if parts[0] == "--":
            text = text[2:].lstrip()
            break
        key = parts[0].removeprefix("--")
        if key == "check" and not resume and key not in opts:
            opts[key], text = _read_check(text)
            continue
        if len(parts) < 2 or key not in {"until", "tokens"} or key in opts:
            raise ValueError('用法 /goal [--until HH:MM] [--tokens N] [--check "命令"] 目标')
        opts[key] = _limit(key, parts[1])
        text = parts[2] if len(parts) == 3 else ""
    if bool(text) == resume:
        raise ValueError("新目标需要正文，/goal resume 仅接受预算选项。")
    return text or None, goals.Options(resume=resume, **opts)


def _record(messages, position, call):
    if call["function"]["name"] != "update_goal" or position >= len(messages):
        return None
    result = messages[position]
    if result.get("tool_call_id") != call["id"]:
        return None
    try:
        outcome = json.loads(result["content"])
        args = json.loads(call["function"]["arguments"])
        if isinstance(outcome, dict) and outcome.get("ok") is True and isinstance(args, dict):
            return args.get("evidence")
    except (ValueError, TypeError):
        return None


def recent_records(messages, origin, limit=5):
    """Derive progress from paired observations without a second persistent log."""
    records = []
    for index in range(len(messages) - 1, origin, -1):
        calls = messages[index].get("tool_calls") or ()
        for pos in reversed(range(len(calls))):
            evidence = _record(messages, index + pos + 1, calls[pos])
            if isinstance(evidence, str) and evidence.strip():
                records.append((index + 1, evidence.strip()[:1200]))
                if len(records) >= limit:
                    return records[::-1]
    return records[::-1]


def panel(app):
    view = Panel("目标进度", app.ui._safe)
    goal = app.session.data.get("goal")
    if not goal:
        view.print("暂无目标。用 /goal [--until HH:MM] [--tokens N] 目标 开始。")
        return view
    view.print(f"目标 · {goals.summary(goal)}\n{goal['objective']}")
    if goal.get("check"):
        view.print("验收命令 · " + goal["check"])
    for index, evidence in recent_records(app.session.messages, goal["origin"]):
        view.print(f"模型记录 #{index} · {evidence}")
    return view


def running(app, argument):
    if argument in ("", "status"):
        view = panel(app)
        return dict(kind="panel", label=view.title, panel=view, lines=[0])
    if argument == "pause" and goals.active(app.session) and app.ui._cancel:
        app.ui._cancel(keep_jobs=True)
        return None
    raise ValueError("运行时可用 /goal 查看进度，或用 /goal pause 暂停当前目标。")


def command(app, argument):
    if argument in ("", "status"):
        view = panel(app)
        if app.ui.editor is not None:
            app.ui.show_panel(view)
        else:
            app.ui.print(view.text())
        return
    if argument == "pause":
        raise ValueError("当前没有正在执行的目标。")
    app.manager.prepare_write()
    if argument == "clear":
        app.session.data.pop("goal", None)
        app.session.save()
        app.ui.notice("已清除目标，保留历史记录和已执行的修改。")
        return
    prompt, options = parse(argument)
    app.run_task(prompt, goal=options)
