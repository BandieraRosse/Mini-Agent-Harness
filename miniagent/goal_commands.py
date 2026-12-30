"""Terminal entry points for session goals."""

from . import goals
from .panels import Panel
from .transcript import format_duration


def add_options(parser):
    parser.add_argument("--goal", action="store_true",
                        help="Pursue a natural-language goal. Use --resume to continue")


def choices(app):
    if app.session.viewer:
        return ("status",)
    if app.ui._busy:
        return ("status", "pause") if goals.active(app.session) else ("status",)
    return ("status", "resume", "clear")


def validate(parser, args):
    if not getattr(args, "goal", False):
        return
    if any((args.view, args.manager, args.list_sessions, args.list_workspaces, args.list_skills)):
        parser.error("--goal requires a writable task session")
    if not (args.prompt or args.task):
        if not args.resume:
            parser.error("--goal requires a task or --resume")
        if args.image or args.clarify:
            parser.error("resuming a goal cannot start clarification or add attachments")


def parse(argument):
    text = argument.strip()
    if text == "resume":
        return None
    if text.split(maxsplit=1)[:1] == ["--"]:
        text = text[2:].lstrip()
    elif text.startswith("--") or text.split(maxsplit=1)[:1] == ["resume"]:
        raise ValueError("请用 /goal 目标正文，或用 /goal resume 恢复。限制和验收要求直接写在目标里。")
    if not text:
        raise ValueError("新目标需要正文。")
    return text


def panel(app):
    view = Panel("目标进度", app.ui._safe)
    goal = app.session.data.get("goal")
    if not goal:
        view.print("暂无目标。用 /goal 目标正文 开始。")
        return view
    duration = format_duration(goals.elapsed_ms(app.session, goal) / 1000)
    view.print(f"目标 · {goals.summary(goal)} · 累计 {duration}")
    view.print(f"复核 {goal.get('reviews', 0)} 次 · 继续 {goal.get('continues', 0)} 次\n{goal['objective']}")
    if goal.get("evidence"):
        label = "旧版验收记录" if "audit_from" in goal else "最近复核"
        view.print(f"{label} · {goal['evidence']}")
    if notice := goals.legacy_notice(goal):
        view.print(notice)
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
    app.run_task(parse(argument), goal=True)
