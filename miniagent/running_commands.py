"""Nonblocking local commands for the enhanced terminal's active task."""
from . import commands, goal_commands, images, model_menu, workspace_diff
from .config import DISPLAYS
from .panels import Panel, TITLES, is_panel
from .session_picker import running_preview
from .sudo import sudo_command


def choose(label, options, select, **fields):
    return dict(kind='choose', label=label, options=options, headings={}, lines=range(len(options)),
                select=select, **fields)


def panel_request(panel):
    return dict(kind='panel', label=panel.title, panel=panel, lines=[0])


def _defer(app, name, operation):
    app.ui._cancel_event.defer(app.ui, name, operation)


def _send(app, argument):
    parts = argument.split(maxsplit=1)
    if len(parts) != 2:
        raise ValueError('用法：/send 会话ID 消息')
    app.ui._cancel_event.start(app.ui, '/send', lambda: app.manager.send(*parts))


def _cancel(app, identifier):
    if len(identifier.split()) != 1:
        raise ValueError('用法：/cancel JOB_ID')
    def stop():
        result = app.processes.cancel(identifier, observe=False, by_user=True)
        if result.get('status') == 'cancelled':
            app.ui.notice(f'后台任务 {identifier} 已取消。')
        elif result.get('complete'):
            app.ui.notice(f'后台任务 {identifier} 已结束。')
        else:
            app.ui.error(result.get('error') or '未确认后台任务已停止。')
    app.ui._cancel_event.start(app.ui, '/cancel', stop)


def _jobs(app, argument):
    def rows():
        options = [('details', '查看全部进程详情')]
        for job in app.processes.list_jobs():
            if not job['complete']:
                command = app.ui._safe(job['command']).replace('\n', ' ')[:120]
                options.append((job['job_id'], f"停止 · {job['job_id']} · {job['elapsed']:.1f}s · {command}"))
        return options
    def select(value):
        if value == 'details':
            return panel_request(commands.info_panel(app, '/jobs', ''))
        return choose(f'停止 {value} 及其子进程？', [(None, '返回'), ('yes', '停止')],
                      lambda _: _cancel(app, value))
    return choose('后台任务', rows(), select, refresh=rows)


def _permissions(app, argument):
    ui = app.ui
    if not argument:
        index = next(i for i, (name, _) in enumerate(commands.PERMISSION_OPTIONS) if name == ui.approval)
        return choose(f'权限 · 当前 {ui.approval}', commands.PERMISSION_OPTIONS,
                      lambda value: _permissions(app, value), index=index)
    if argument == 'rules':
        panel = Panel('审批规则', ui._safe)
        panel.print('\n\n'.join(detail for _, detail in sorted(ui.approval_rules)) or '没有记住的命令。')
        return panel_request(panel)
    commands.permissions(ui, argument)


def _configure(app, operation):
    previous = app.agent.client
    try:
        operation()
    finally:
        if previous is not app.agent.client:
            app.ui._cancel_event.bind_client(app.agent.client, app.session)
            app.agent._sync_vision()


def _switch(app, argument):
    model, _, effort = argument.partition(' ')
    model, effort = model_menu.resolve_model_argument(app.config, app.known_models, model, effort)
    if model != app.config.model and model not in app.known_models:
        raise ValueError('运行中仅支持当前来源已列出的模型，请在空闲时刷新列表。')
    config = app.model_config(model, effort)
    if config.endpoint != app.config.endpoint:
        raise ValueError('运行中不能切换接口。')
    if config.reasoning_effort not in model_menu.effort_levels(config, model):
        raise ValueError('该模型不支持所选思考档位。')
    action = app.ui._cancel_event
    with app.ui._lock:
        action.switching_model = True
    try:
        if not images.supported(config, app.args.vision):
            if images.reserve(app.session) or app.ui._pending_queue.media_count():
                raise ValueError('当前上下文含媒体，不能切换到不支持媒体的模型。')
        if images.audio_route(app.config, app.args.vision) != images.audio_route(config, app.args.vision):
            if pending := app.ui._pending_queue.pending_media():
                images.require_media(config, app.args.vision, pending)
            for _, refs in images.active_batches(app.session, config):
                images.require_media(config, app.args.vision, images.load_batch(app.session, refs, config))
        _configure(app, lambda: app.change_model(argument))
    finally:
        action.switching_model = False


def _model(app, argument):
    if argument == 'refresh':
        raise ValueError('运行中使用已有模型列表，刷新请等任务停止。')
    if argument:
        return _defer(app, '/model', lambda: _switch(app, argument))
    names = {app.config.model: '', **app.known_models}
    families = model_menu.model_families(app.config, names)
    def levels(model):
        group, variants = families[model]
        if variants.keys() != {'auto'}:
            options = [(f'{name} auto', level) for level, name in variants.items()]
        elif model_menu._supports_effort(model, group):
            options = [(f'{model} {v}', v) for v in model_menu.effort_levels(app.config, model)]
        else:
            options = [(f'{model} auto', 'auto')]
        if len(options) == 1:
            return _model(app, options[0][0])
        return choose('思考档位 · ' + app.ui._safe(model), options, lambda value: _model(app, value))
    return choose('模型 · 当前来源', [(name, app.ui._safe(name)) for name in families], levels)


def _mode(app, command, argument):
    if not argument:
        return commands.inspect_session(app, command, '')
    def apply():
        _configure(app, lambda: commands.inspect_session(app, command, argument))
    _defer(app, command, apply)


_TERMINAL = {'idle_timeout': ('断连退出（分钟）', ('0', '5', '15', '30', '60')),
             'heartbeat': ('心跳（秒）', ('0', '10', '15', '30', '60')),
             'disconnect': ('断开策略', ('save', 'background', 'exit'))}


def _settings(app, argument):
    if not argument:
        options = [('thinking', '思考内容显示'), *((k, v[0]) for k, v in _TERMINAL.items()),
                   ('markdown_mode', '正文标记')]
        return choose('运行中设置', options, lambda key: _settings(app, key))
    key, _, value = argument.partition(' ')
    if key == 'thinking':
        def display(v):
            _defer(app, '/settings thinking', lambda: _configure(app, lambda: app.set_mode(thinking_display=v)))
        return choose('思考内容显示', [(v, v) for v in DISPLAYS], display)
    if key == 'markdown_mode':
        if not value:
            return choose('正文标记', commands.MARKDOWN_OPTIONS, lambda v: _settings(app, f'{key} {v}'),
                          index=int(app.ui.markdown_mode == 'detailed'))
        return _defer(app, '/settings ' + key, lambda: commands.set_markdown_mode(app, value))
    if key not in _TERMINAL:
        raise ValueError('运行中仅能设置思考显示和终端偏好。')
    label, values = _TERMINAL[key]
    if not value:
        return choose(label, [(v, v) for v in values], lambda v: _settings(app, f'{key} {v}'))
    if key != 'disconnect' and value.isdecimal():
        value = int(value)
    elif key != 'disconnect' or value not in values:
        raise ValueError('无效的终端偏好值。')
    def save():
        app.preferences.save_terminal(key, value)
        app.ui.notice('终端偏好已保存，下次启动生效。')
    _defer(app, '/settings ' + key, save)


def _media(app, argument):
    queue = app.ui._pending_queue
    action = app.ui._cancel_event
    if not argument or argument == 'clear':
        if argument:
            action.media_reserved -= len(queue.media)
            queue.media.clear()
        app.ui.notice(f'下一条本窗口追加消息有 {len(queue.media)} 个附件。')
        return
    images.require_images(app.config, app.args.vision)
    def stage(batch):
        if action.switching_model:
            raise ValueError('模型正在切换，请切换完成后再添加附件。')
        images.require_media(app.config, app.args.vision, batch)
        # Include messages taken off the queue but not yet journaled by the writer.
        occupied = max(action.media_reserved, queue.media_count() + images.active_count(app.session))
        if occupied + len(batch) > images.MAX_IMAGES:
            raise ValueError('本轮最多附加 4 个附件。')
        action.media_reserved = occupied + len(batch)
        queue.media.extend(batch)
        app.ui.notice(f'已附加 {len(queue.media)} 个附件，随下一条本窗口追加消息发送。/media clear 移除。')
    def load():
        batch = commands.read_media(app, argument)
        images.validate_batch(app.session, batch)
        return {'apply': lambda: stage(batch)}
    return load


def _compact(app, argument):
    def perform():
        if not app.agent.compact(force=True, instructions=argument):
            app.ui.notice('当前没有需要压缩的较早上下文。')
    _defer(app, '/compact', perform)


_HANDLERS = {
    '/goal': goal_commands.running, '/resume': running_preview, '/view': running_preview,
    '/shell': commands.shell_menu, '/sudo': lambda app, arg: sudo_command(app, arg, running=True),
    '/send': _send, '/jobs': _jobs, '/cancel': _cancel,
    '/permissions': _permissions, '/approval': _permissions, '/model': _model,
    '/thinking': lambda app, arg: model_menu.thinking(app, arg, live=_model, picker=choose),
    '/media': _media, '/image': _media, '/settings': _settings, '/compact': _compact,
    '/diff': lambda app, arg: lambda: workspace_diff.show(app, arg, running=True),
}
_DEFERRED = {'/rename', '/save'}
_MODES = {'/search'}
NAMES = frozenset(name[1:] for name in set(_HANDLERS) | TITLES.keys() | _DEFERRED | _MODES)


def dispatch(app, text):
    command, *args = text.split(maxsplit=1)
    argument = args[0].strip() if args else ''
    if command in _HANDLERS:
        return _HANDLERS[command](app, argument)
    if command in _MODES:
        return _mode(app, command, argument)
    if command in _DEFERRED:
        if command == '/rename' and not argument:
            raise ValueError('用法：/rename 标题')
        return _defer(app, command, lambda: commands.dispatch(app, text))
    if is_panel(command, argument):
        def load():
            return panel_request(commands.info_panel(app, command, argument))
        return load if command in ('/usage', '/stats', '/logs') else load()
    raise ValueError('该命令需在任务停止后执行。输入 / 查看运行中可用的命令。')
