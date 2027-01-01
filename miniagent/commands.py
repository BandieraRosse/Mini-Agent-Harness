"""Interactive slash commands. Application owns session transitions."""
from .capabilities import capability_status
from .config import API_MODES, DISPLAYS, key_path, user_directory, write_private
from .input import COMMON, MenuBack
from .local_shell import open_shell, running_shell, shell_request
from .model_menu import SWITCH_SOURCE, pick_model, thinking
from .panels import Panel, TITLES, UsageTabs, summary_rows
from .settings import edit_key, select_source
from .ui import HELP


def __getattr__(name):
    if name == "capture":
        from .capture import capture
        globals()["capture"] = capture
        return capture
    if name in {"management", "images", "profiles", "session_picker"}:
        from importlib import import_module
        module = import_module(f".{name}", __package__)
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def skill_errors(ui, skills):
    for entry in skills.errors:
        ui.notice(f"跳过无法读取或格式无效的 Skill {entry}")


def show_skills(ui, skills):
    for scope in ("system", "workspace", "global"):
        for name, description, implicit, source in skills.list(scope):
            flag = "" if implicit and skills.auto else " [仅显式]"
            ui.print(f"${source}:{name}{flag}  {description}")
    if not skills.entries:
        ui.print("没有发现可用的 Skill。")


PERMISSION_OPTIONS = [
    ("ask", "ask — 每次文件修改和命令执行前确认"),
    ("trust", "trust — 信任当前项目会话（Shell 使用当前用户权限）"),
    ("read-only", "read-only — 仅允许读取，不执行命令或修改文件"),
]


def permissions(ui, argument):
    if not argument:
        argument = ui.choose(f"权限 · 当前 {ui.approval}", PERMISSION_OPTIONS)
        if not argument:
            return
    if argument == 'rules':
        ui.print('\n\n'.join(detail for _, detail in sorted(ui.approval_rules)) or '没有记住的命令。')
        return
    if argument == 'reset':
        ui.approval_rules.clear()
        ui.notice('已清除本会话记住的命令。')
        return
    if argument not in {"ask", "trust", "read-only"}:
        raise ValueError("用法：/permissions ask|trust|read-only|rules|reset")
    ui.approval = argument
    if argument == "read-only" and getattr(ui, "sudo", None):
        ui.sudo.revoke()
    ui.notice(f"权限模式: {argument}")


def welcome(ui, home):
    from .launcher import shortcut_available
    if shortcut_available() and home:
        ui.print('快捷启动：下次直接输入 ma 即可启动 MiniAgent', '33')
    ui.notice("/model 切换来源、网关和模型 · /settings 配置密钥与偏好 · /search 联网 · / 查看命令")
    ui.mark_startup()


def startup_notices(app):
    # Restoring a session clears earlier notices, so configure the title here.
    if app.policy and not app.session.viewer:
        from .vscode_title import auto_configure
        auto_configure(app.ui)
    search(app, "")
    if not app.args.resume:
        app.ui.mark_startup()


def search(app, argument):
    if argument not in ("", "on", "off", "auto", "native", "bing", "exa"):
        raise ValueError("用法：/search [auto|native|bing|exa|off]")
    if argument == "exa" and not app.exa_key:
        raise ValueError("请先在 /settings 配置 Exa 密钥。")
    if argument:
        enabled = argument != "off"
        mode = "auto" if argument in ("on", "off") else argument
        app.preferences.save_search(enabled, mode)
        app.args.search = app.agent.tools.search_enabled = enabled
        app.set_mode(search_mode=mode)
    modes = {"auto": "自动（优先厂商搜索，回退 Bing）", "native": "厂商搜索", "bing": "Bing", "exa": "Exa"}
    status = f"联网已开启 · {modes.get(app.config.search_mode, '自动')}" if app.args.search else "联网已关闭"
    app.ui.notice(status + (" · 已保存" if argument else ""))


def mode_command(app, command, argument):
    key = "api_mode" if command == "/api" else "thinking_display"
    if argument:
        app.set_mode(**{key: argument})
    value = getattr(app.config, key)
    if command == "/api":
        protocol = "Responses" if app.agent.client.config.uses_responses else "Chat Completions"
        app.ui.notice(f"API · {value} · {protocol}")
    else:
        app.ui.notice(f"思考显示 · {value}")


MARKDOWN_OPTIONS = [('basic', '原版（默认） · 保留 >、--- 和 [x]'),
                    ('detailed', '详细 · 显示 │、─── 和 ☑')]


def set_markdown_mode(app, value):
    if value not in dict(MARKDOWN_OPTIONS):
        raise ValueError('正文标记仅支持 basic 或 detailed。')
    app.preferences.save_terminal('markdown_mode', value)
    app.ui.set_markdown_mode(value)
    app.ui.notice('正文标记已切换为' + ('详细。' if value == 'detailed' else '原版。'))


def terminal_settings(app):
    ui = app.ui
    key = None
    while True:
        key = ui.choose("终端设置", [("idle_timeout", "断连后退出（分钟）"), ("heartbeat", "SSH 心跳（秒）"),
                                    ("disconnect", "终端挂断时"), ("vscode", "VS Code 动态标题"),
                                    ("markdown_mode", "正文标记（引用、分隔线、任务清单）")],
                        default=key, back=True)
        if not key:
            return
        try:
            if key == "vscode":
                if app.session.viewer:
                    ui.notice("查看会话时不能更改 VS Code 用户设置。")
                    return
                from .vscode_title import configure
                return configure(ui)
            value = _terminal_value(ui, key)
            break
        except MenuBack:
            continue
    if value is None:
        return
    if key == 'markdown_mode':
        set_markdown_mode(app, value)
    else:
        app.preferences.save_terminal(key, value)
        ui.notice("终端偏好已保存，下次启动生效。")


def _terminal_value(ui, key):
    if key == 'markdown_mode':
        return ui.choose('正文标记', MARKDOWN_OPTIONS, default=ui.markdown_mode, back=True)
    if key == "disconnect":
        return ui.choose("断开策略", [("save", "保存并中断"), ("background", "允许时继续后台运行"),
                                      ("exit", "停止并退出")], back=True)
    text = ui.ask("请输入整数，0 关闭", back=True).strip()
    if not text.isdecimal():
        raise ValueError("请输入非负整数。")
    return int(text)


def settings(app, command, argument):
    if command == "/provider":
        return _change_source(app, argument, back=False)
    config = app.config
    options = [
        ("credentials", "设置 API key（临时使用 / 长期保存）"),
        ("api", f"API 协议 · {config.api_mode}"),
        ("thinking", f"思考内容显示 · {config.thinking_display}"),
        ("exa", "设置 Exa 搜索密钥"),
        ("terminal", "终端设置（正文标记、心跳、断连与 VS Code 标题）"),
        ("location", "查看配置和密钥文件位置"),
    ]
    action = None
    while True:
        action = app.ui.choose(f"设置 · {config.provider}/{config.model}", options, default=action)
        try:
            return _setting(app, action)
        except MenuBack:
            continue


def _change_source(app, argument, *, back):
    updated = select_source(app.ui, app.preferences, app.config, argument, back=back)
    if not updated or (back and (updated.provider, updated.base_url) == (app.config.provider, app.config.base_url)):
        return False
    app.preferences.save(updated)
    app.new_session(provider=updated)
    return True


def model_picker(app, *, force=False, allow_source=True):
    app.refresh_models(force=force)
    selected = None
    while True:
        picked = pick_model(app.ui, app.config, app.known_models, lambda name: app.model_config(name).reasoning_effort,
                            allow_source=allow_source, selected=selected)
        if picked is not SWITCH_SOURCE:
            return picked
        selected = SWITCH_SOURCE
        try:
            if _change_source(app, "", back=True):
                app.refresh_models()
                selected = None
        except MenuBack:
            continue


def _setting(app, action):
    ui, preferences, config = app.ui, app.preferences, app.config
    if action == "credentials":
        app.connect(edit=True)
        preferences.save(config)
        ui.notice("凭据已就绪。")
    elif action == "exa":
        key, save = edit_key(ui, app.redact, "Exa API key")
        from . import profiles
        app.agent.fixed = profiles.fixed(app)
        app.exa_key = app.agent.tools.exa_key = key
        if save:
            write_private(user_directory() / "keys" / "exa.key", key + "\n")
        search(app, "")
    elif action == "terminal":
        terminal_settings(app)
    elif action in ("api", "thinking"):
        protocol = action == "api"
        choices = API_MODES if protocol else DISPLAYS
        value = ui.choose("API 协议" if protocol else "思考内容显示", [(v, v) for v in choices],
                          default=config.api_mode if protocol else config.thinking_display, back=True)
        if value:
            mode_command(app, "/" + action, value)
    elif action == "location":
        ui.print(f"用户配置: {preferences.path}\n当前 API key: {key_path(config)}")


def status_rows(app):
    ui, workspace, config, args = app.ui, app.workspace, app.config, app.args
    session, agent = app.session, app.agent
    permission = {'ask': '按需确认', 'read-only': '只读', 'trust': '信任项目'}
    rows = [("模型", f"{config.provider}/{config.model} · 思考 {config.reasoning_effort}"),
            ("权限", f"{permission.get(ui.approval, ui.approval)} · 自动保存{'开启' if session.enabled else '关闭'}"),
            ("目录", str(workspace))]
    if session.data.get("agent_profile") and not ui.browser:
        rows.append(("配置预设", session.data["agent_profile"]))
    if goal := session.data.get("goal"):
        from .goals import summary
        rows.append(("目标", summary(goal) + " · " + goal["objective"][:120]))
    rows.extend([('', ''), ('会话', f"{session.data['id']} · {len(session.messages)} 条消息"),
                 ('能力', capability_status(agent, args.vision, compact=True, search_visible=ui.browser))])
    if not ui.has_status_bar:
        rows.extend(zip(('估算', '用量'), ui.statistics().splitlines()))
    return [(key, ui._safe(value)) for key, value in rows]


def info_panel(app, command, argument, *, tab=0):
    panel = Panel(TITLES[command], app.ui._safe, tables=app.ui.editor is not None)
    if command == "/status":
        panel.status(status_rows(app))
    elif command == "/help":
        panel.print(HELP)
        if getattr(app, "agent", None) and app.agent.tools.rag_enabled:
            panel.print("/corpus help 管理语料库；/corpus embedding help 配置向量服务。")
    elif command in ("/usage", "/stats"):
        if argument:
            raise ValueError('/usage 不接受参数，请在面板中切换标签。')
        return UsageTabs(app, show_usage).page(tab)
    elif command == "/jobs":
        show_jobs(panel, app.processes.list_jobs())
    elif command == "/logs":
        show_usage(app, "logs", panel)
    else:
        if not app.ui._busy:
            app.skills.refresh()
        skill_errors(panel, app.skills)
        show_skills(panel, app.skills)
    return panel


def work(app, command, argument):
    ui, agent = app.ui, app.agent
    if command == "/clarify":
        app.clarify_next = True
        if argument:
            app.run_task(argument)
        else:
            ui.notice("下一条新任务将先澄清需求。")
    elif command == "/continue":
        if argument:
            raise ValueError("用法：/continue（不接受参数）")
        if not agent.can_continue:
            raise ValueError("当前会话没有可继续的任务。")
        app.run_task()
    elif command == "/cancel":
        if not argument or len(argument.split()) != 1:
            raise ValueError("用法：/cancel JOB_ID")
        ui.tool("cancel_command", {"job_id": argument})
        ui.result(app.processes.cancel(argument, observe=False, by_user=True))
    elif command == "/compact":
        app.connect()
        options = {"instructions": argument} if argument else {}
        if not ui.run_action(lambda: agent.compact(force=True, **options), client=agent.client,
                             processes=app.processes, allow_input=True):
            ui.notice("当前没有需要压缩的较早上下文。")


def show_stop(app, *, paused):
    ui = app.ui
    ui.end_stream()
    if not paused and ui.editor is None:
        app.processes.cancel_all()
    if paused:
        ui.notice("已暂停，可用 /continue 继续。" if app.agent.can_continue else "操作已中断。")
    else:
        ui.notice("当前工作已中断；输入 /continue 可继续任务。" if app.agent.can_continue
                  else "当前工作已中断；可以继续输入。")
    if paused and (running := sum(not row["complete"] for row in app.processes.list_jobs())):
        ui.notice(f"仍有 {running} 个进程在运行。用 /jobs 查看，/cancel ID 停止。")


def manage_jobs(app):
    jobs = app.processes.list_jobs()
    if not any(not job["complete"] for job in jobs):
        return app.ui.show_panel(info_panel(app, "/jobs", ""))
    options = [("details", "查看全部进程详情")]
    options.extend((job["job_id"], f"停止 · {job['elapsed']:.1f}s · {app.redact(job['command'])}")
                   for job in jobs if not job["complete"])
    selected = app.ui.choose("后台任务", options)
    if selected == "details":
        app.ui.show_panel(info_panel(app, "/jobs", ""))
    elif selected and app.ui.choose(f"停止 {selected} 及其子进程？", [("no", "返回"), ("yes", "停止")]) == "yes":
        work(app, "/cancel", selected)


def show_jobs(ui, jobs):
    if not jobs:
        ui.notice("当前没有进程记录。")
        return
    rows = [("ID", "用途", "状态", "耗时", "命令")]
    for job in jobs:
        status = {"running": "运行中", "cancelled": "已取消", "timed_out": "超时"}.get(
            job["status"], "已完成" if job["ok"] else "失败")
        if job["exit_code"] is not None:
            status += f' ({job["exit_code"]})'
        rows.append((job["job_id"], job["purpose"], status, f'{job["elapsed"]:.1f}s', job["command"]))
    if ui.editor is not None:
        ui.table(rows)
    else:
        ui.print("\n".join("  ".join(row) for row in rows))


def inspect_session(app, command, argument):
    ui, session = app.ui, app.session
    if command == "/save":
        if not session.messages:
            ui.notice("尚无对话，无需保存。")
            return
        session.save()
        ui.notice(f"已保存 {session.path}" if session.enabled else "当前为 --no-save 模式，会话仅保存在内存。")
    elif command == '/thinking':
        return thinking(app, argument)
    elif command == '/api':
        mode_command(app, command, argument)
    elif command == "/search":
        search(app, argument)


def show_workspaces(ui):
    from .storage import home, workspaces
    ui.notice(f"存储目录 {home()}")
    for row in workspaces():
        missing = "" if row["exists"] else "（目录已移除）"
        ui.print(f"{row['count']:4}  {row['path']}{missing}")


def image_command(app, argument):
    from . import images
    if not argument or argument == "clear":
        if argument:
            app.pending_images.clear()
        enabled = "可用" if images.supported(app.config, app.args.vision) else "未启用"
        audio = images.audio_route(app.config, app.args.vision) or '关闭'
        app.ui.notice(f"媒体输入{enabled}，音频 {audio}，待发送 {len(app.pending_images)} 个附件。")
        return
    images.require_images(app.config, app.args.vision)
    app.add_images(read_media(app, argument))


def read_media(app, argument):
    from . import images
    if argument in ("paste", "screenshot"):
        capture_fn = globals().get("capture") or __getattr__("capture")
        return [capture_fn(argument)]
    if argument.startswith("#") and argument[1:].isdigit():
        return images.archived(app.session, int(argument[1:]))
    return [images.read_image(app.agent.tools._path(argument.strip('"')))]


VIEW_COMMANDS = {"/diff", "/exit", "/quit", "/view", "/takeover", "/resume", "/session", "/sessions", "/workspaces",
                 "/status", "/logs", "/usage", "/stats", "/help", "/new", "/clear", "/manager"}


def bind_completer(app, completer):
    from . import goal_commands
    from .session_picker import SessionChoices
    from .running_commands import NAMES
    if getattr(app, 'interactive', False) and not app.args.manager:
        app.session.catalog.prewarm(app.session)
    completer.menu = lambda: menu_names(app)
    completer.allowed = lambda name: not app.ui._busy or name in NAMES
    completer.skill_choices = app.skills.list
    completer.choices.update(model=lambda: app.known_models, goal=lambda: goal_commands.choices(app),
                             resume=SessionChoices(app), view=SessionChoices(app, viewing=True),
                             send=SessionChoices(app, sending=True),
                             cancel=lambda: [j['job_id'] for j in app.processes.list_jobs() if not j['complete']])


def menu_names(app):
    if app.ui._busy:
        from .running_commands import NAMES
        return NAMES
    if app.session.viewer:
        return {name for name in COMMON | {"takeover"} if "/" + name in VIEW_COMMANDS}
    names = set(COMMON)
    names.add("sudo")
    if app.agent.can_continue:
        names.add("continue")
    if app.processes.has_jobs:
        names.add("jobs")
    return names


def session_command(app, command, argument):
    manager = app.manager
    if command == "/resume" and argument == "manage":
        manager.menu()
    elif command == "/resume" and argument:
        app.load(argument)
    elif command in ("/session", "/sessions", "/resume"):
        from .session_picker import SessionPicker
        SessionPicker(manager, argument).run()
    elif command == "/send":
        parts = argument.split(maxsplit=1)
        if len(parts) != 2:
            raise ValueError("用法：/send 会话ID 消息")
        manager.send(*parts)
    elif command == "/manager":
        manager.menu(argument)
    elif command == "/view":
        app.load(argument or "latest", view=True)
    elif command in ("/takeover", "/detach"):
        manager.handoff(command == "/detach")
    elif command == "/rename":
        manager.change(app.session.data["id"], title=argument)
    elif command == "/archive":
        manager.change(argument or app.session.data["id"], archived=True)
    else:
        return False
    return True


def running(app, text):
    from .running_commands import dispatch
    return dispatch(app, text)


def shell_menu(app, argument):
    argv, details = shell_request(app, argument)
    def launch():
        app.ui._app.create_background_task(running_shell(app, argv))
    if app.ui.approval == "trust":
        launch()
        return None
    return dict(kind="choose", label=app.ui._safe(details.replace("\n", " · ")), launch=launch,
                options=[("back", "取消"), ("launch", "允许进入交互 Shell（内部命令不逐条审批）")],
                headings={}, lines=[0, 1])


def dispatch(app, prompt):
    """Return True only when the interactive loop should exit."""
    parts = prompt.split(maxsplit=1)
    command, argument = parts[0], parts[1].strip() if len(parts) == 2 else ""
    if command == "/stats":  # Legacy spelling, deliberately absent from completion.
        command = "/usage"
    if command == "/goal":
        from .goal_commands import command as goal_command
        goal_command(app, argument)
        return False
    if command in {"/exit", "/quit"}:
        app.session.flush()
        return True
    if command == "/update":
        from .updates import check_for_update
        if check_for_update(app.ui, announce_current=True):
            app.session.flush()
            return True
        return False
    if command not in VIEW_COMMANDS:
        app.manager.prepare_write()
    if session_command(app, command, argument):
        return False
    from . import management
    if not management.handle(app, command, argument):
        local(app, command, argument)
    return False


def show_panel(app, command, argument):
    ui = app.ui
    if command == "/jobs" and ui.editor is not None:
        return manage_jobs(app)
    panel = info_panel(app, command, argument)
    if ui.editor is not None:
        ui.show_panel(panel)
    elif panel.tabs:
        panel.tabs.plain(ui)
    elif command == "/status":
        ui._write([('', panel.text() + '\n\n')])
    else:
        ui.print(panel.text())


def local(app, command, argument):
    ui = app.ui
    if command in {"/new", "/clear"}:
        app.new_session(clear=command == "/clear")
    elif command == "/shell":
        open_shell(app, argument)
    elif command == "/diff":
        from .workspace_diff import show
        show(app, argument)
    elif command == "/sudo":
        from .sudo import sudo_command
        sudo_command(app, argument)
    elif command == "/workspaces":
        show_workspaces(ui)
    elif command in ("/media", "/image"):
        image_command(app, argument)
    elif command in {"/continue", "/cancel", "/compact", "/clarify"}:
        work(app, command, argument)
    elif command in TITLES:
        show_panel(app, command, argument)
    elif command in {"/save", "/search", "/api", "/thinking"}:
        inspect_session(app, command, argument)
    elif command in {"/permissions", "/approval"}:
        permissions(ui, argument)
    elif command in {"/settings", "/provider"}:
        settings(app, command, argument)
    elif command == "/model":
        app.change_model(argument)
    elif command == "/paste" and ui.editor:
        ui.notice("增强输入支持 Alt+Enter/Ctrl+J 换行，也可直接粘贴多行。")
    else:
        ui.error("未知命令或参数；输入 /help 查看帮助。")


def show_usage(app, argument, ui=None):
    from . import usage
    ui = ui or app.ui
    if argument == 'summary':
        ui.status(summary_rows(app.ui))
    elif argument == "diagnostics":
        ui.print(app.ui.statistics(include_compression=True))
        ui.print(capability_status(app.agent, app.args.vision))
    elif argument == "logs":
        ui.print("\n".join(app.session.recent_logs()) or "当前工作目录暂无压缩诊断记录。")
    elif argument == 'windows':
        from .window_usage import show
        show(ui, app.session.data)
    elif argument in ('turns', 'turn_report'):
        show_turn_statistics(ui, app.session, recent_first=argument == 'turns')
    elif argument == "performance":
        from .performance import report
        ui.print("\n".join(report(app.session.data)))
    elif argument == "audit":
        ui.print("\n".join(usage.report(usage.summarize(app.session.data))))
    elif argument == "budget":
        ui.print("\n".join(usage.budget(app.agent)))
    elif argument == 'history':
        ui.print('\n'.join(usage.report(usage.history(app.session))))
    else:
        show_tool_statistics(ui, app.agent, argument == 'calls', concise=argument == 'tools')


def show_turn_statistics(ui, session, *, recent_first=True):
    turns = session.data.get("turn_usage", {})
    if not turns:
        ui.notice("暂无逐轮用量。旧会话的累计用量无法拆分。")
        return
    ui.print('最近的任务在前，编号为任务起始消息。' if recent_first else
             '逐轮用量（按任务起始消息编号，仅含开始统计后收到的模型回复）')
    rows = [("任务", "请求", "输入", "含缓存", "输出", "含推理")]
    for key, row in sorted(turns.items(), key=lambda item: int(item[0]), reverse=recent_first):
        def count(field):
            if field not in row:
                return "未知"
            return f"{row[field]:,}" + ("+未知" if row.get(field + "_missing") else "")

        compact = f"（含压缩 {row['compactions']} 次）" if row.get("compactions") else ""
        if ui.editor is not None:
            rows.append((f"#{int(key)+1}", f"{row['requests']}{compact}", count("prompt"), count("cached"),
                         count("completion"), count("reasoning")))
            continue
        ui.print(f"#{int(key) + 1}  请求 {row['requests']} 次{compact} | "
                 f"输入 {count('prompt')}（含缓存 {count('cached')}） | "
                 f"输出 {count('completion')}（含推理 {count('reasoning')}）")
    if len(rows) > 1:
        ui.table(rows)


def show_tool_statistics(ui, agent, details, *, concise=False):
    totals = {}
    automatic_polls = 0
    repeats = {}
    for call_id, call in agent.tool_statistics().items():
        tool = call["name"]
        row = totals.setdefault(tool, [0, 0, 0, 0, 0])
        arguments, result, outcome = call["arguments"], call["result"], call["outcome"]
        row[0] += 1
        row[1] += outcome == "failed"
        row[2] += outcome == "unknown"
        row[3] += arguments
        row[4] += result
        automatic = tool == "poll_command" and call_id.startswith("runtime_")
        automatic_polls += automatic
        if call.get("repeat"):
            repeats[tool] = repeats.get(tool, 0) + 1
        if details:
            source = "  自动轮询" if automatic else "  相同结果" if call.get("repeat") else ""
            ui.print(f"{tool}  {call_id}{source}  {outcome}  参数 {arguments:,} | 结果 {result:,}")
    if not totals:
        ui.notice("当前会话没有匹配的工具调用。")
        return
    if not details:
        ranked = sorted(totals.items(), key=lambda item: (-(item[1][3] + item[1][4]), item[0]))
        if concise:
            _tool_summary(ui, ranked)
        else:
            _tool_totals(ui, ranked, automatic_polls, repeats)


def _tool_summary(ui, ranked):
    names = {'read_file': '读取文件', 'write_file': '写入文件', 'edit_file': '编辑文件',
             'search_text': '搜索文本', 'list_directory': '查看目录', 'find_files': '查找文件',
             'run_command': '执行命令', 'poll_command': '查询进程', 'cancel_command': '停止进程',
             'web_fetch': '读取网页', 'web_search': '联网搜索', 'view_image': '查看图片',
             'read_skill': '读取技能', 'read_history': '回读历史', 'read_tool_result': '回读结果'}
    ui.print('按估算用量排序，含参数和返回结果。')
    rows = [('工具', '估算 tokens', '调用', '失败')]
    for name, (count, failed, unknown, args, result) in ranked:
        failures = f'{failed}（另有 {unknown} 次未知）' if unknown else str(failed)
        rows.append((names.get(name, name), f'{args + result:,}', count, failures))
    ui.table(rows)


def _tool_totals(ui, totals, automatic_polls, repeats):
    ui.print("会话工具统计（估算 token）")
    rows = [("工具", "次数", "失败", "未知", "参数", "结果", "合计", "备注")]
    for tool, (count, failures, unknown, arguments, result) in totals:
        note = ""
        if tool == "poll_command":
            note = f"模型发起 {count - automatic_polls} 次 | 自动轮询 {automatic_polls} 次"
        if tool in ("read_file", "search_text"):
            note = f"重复且结果相同 {repeats.get(tool, 0)} 次"
        if ui.editor is not None:
            rows.append((tool, count, failures, unknown, f"{arguments:,}", f"{result:,}", f"{arguments+result:,}", note))
        else:
            ui.print(f"{tool}  {count} 次 | 失败 {failures} | 未知 {unknown} | "
                     f"参数 {arguments:,} | 结果 {result:,} | 合计 {arguments + result:,}")
            if note:
                ui.print(f"  {note}")
    if len(rows) > 1:
        ui.table(rows)


def show_sessions(ui, session):
    items = session.list_saved(brief=True)
    if not items:
        ui.notice("当前项目没有保存的会话。")
    for item in items[:30]:
        ui.print(f"{item['id']}  {item['title']}")
