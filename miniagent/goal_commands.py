"""Terminal entry points for session goals."""

from . import goals


def add_options(parser, positive_int):
    parser.add_argument("--goal", action="store_true",
                        help="Pursue a task until verified or blocked. With --resume alone, resume its goal")
    parser.add_argument("--goal-until", metavar="HH:MM", type=goals.deadline,
                        help="Stop goal work at the next occurrence of this local time")
    parser.add_argument("--goal-tokens", metavar="N", type=positive_int,
                        help="Cumulative input plus output token budget for this goal")


def validate(parser, args):
    if not getattr(args, "goal", False):
        if getattr(args, "goal_until", None) or getattr(args, "goal_tokens", None):
            parser.error("goal limits require --goal")
        return
    if any((args.view, args.manager, args.list_sessions, args.list_workspaces, args.list_skills)):
        parser.error("--goal requires a writable task session")
    if not (args.prompt or args.task):
        if not args.resume:
            parser.error("--goal requires a task or --resume")
        if args.image or args.clarify:
            parser.error("resuming a goal cannot start clarification or add attachments")
    if args.goal_tokens and args.goal_tokens > 2**53:
        parser.error("--goal-tokens is too large")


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
        if len(parts) < 2 or key not in {"until", "tokens"} or key in opts:
            raise ValueError("用法 /goal [--until HH:MM] [--tokens N] 目标")
        if key == "until":
            opts[key] = goals.deadline(parts[1])
        elif parts[1].isascii() and parts[1].isdigit() and 0 < int(parts[1]) <= 2**53:
            opts[key] = int(parts[1])
        else:
            raise ValueError("请提供正整数 token 总预算。")
        text = parts[2] if len(parts) == 3 else ""
    if bool(text) == resume:
        raise ValueError("新目标需要正文，/goal resume 仅接受预算选项。")
    return text or None, goals.Options(resume=resume, **opts)


def command(app, argument):
    if argument in ("", "status"):
        goal = app.session.data.get("goal")
        if not goal:
            app.ui.notice("暂无目标。用 /goal [--until HH:MM] [--tokens N] 目标 开始。")
            return
        app.ui.notice(f"目标 · {goals.summary(goal)}\n{goal['objective']}")
        if goal["evidence"]:
            app.ui.notice("模型记录 · " + goal["evidence"])
        return
    app.manager.prepare_write()
    if argument == "clear":
        app.session.data.pop("goal", None)
        app.session.save()
        app.ui.notice("已清除目标，保留历史记录和已执行的修改。")
        return
    prompt, options = parse(argument)
    app.run_task(prompt, goal=options)
