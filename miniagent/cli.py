"""CLI wiring and interactive connection settings."""

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__, profiles, rag, window_usage
from .api import APIError, ChatClient
from .config import DEFAULT_OUTPUT_TOKENS, PROVIDERS, Preferences, load_api_key, load_exa_key, load_saved_api_key
from .config import API_MODES, EFFORTS, DISPLAYS, GRAMMAR_MODES, SEARCH_MODES
from .model_cache import ModelCache
from .model_menu import model_menu, resolve_model_argument
from .settings import select_source, credentials, DisconnectedClient, reuse_source
from .context import fixed_messages
from .core import Agent
from .composer import MediaPrompt
from .budget import CONTEXT_TOKENS
from .processes import ProcessManager
from .security import Redactor
from .sessions import Session, now
from .session_manager import SessionManager
from .shared_input import receiving
from .lifecycle import IdleTimeout, TerminalPolicy, log_event
from .skills import SkillLibrary
from .tools import ToolRegistry
from .ui import Terminal, TurnPaused
from . import background, commands, events, goal_commands, goals, images, reattach


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return number


def _terminal_options(result):
    goal_commands.add_options(result)
    result.add_argument("--clarify", action="store_true", help="Clarify the next new task before execution")
    result.add_argument("--max-questions", type=positive_int, default=3, help="Maximum answers per clarification (default 3)")
    result.add_argument("--no-auto-title", action="store_true", help="Use the first message as title without an extra model request")
    result.add_argument("--manager", action="store_true", help="Open session manager")
    result.add_argument("--idle-timeout", type=nonnegative, metavar="MIN", help="Exit after terminal detachment (default 30 minutes, 0 disables)")
    result.add_argument("--heartbeat", type=nonnegative, metavar="SEC", help="SSH terminal round trip (default 15, 0 disables)")
    result.add_argument("--disconnect", choices=("save", "background", "exit"))
    result.add_argument("task", nargs="?", help="Run one task and exit")
    result.add_argument("-p", "--prompt", help="Run one task and exit (alternative to positional task)")
    result.add_argument("-i", "--image", "--media", action="append", default=[], metavar="PATH",
                        help="Attach a workspace image, audio or video file to the next task (repeat up to four times)")
    result.add_argument("--list-skills", action="store_true", help="List available Skills and exit")
    result.add_argument("--list-workspaces", action="store_true", help="List stored workspace paths and session counts")
    result.add_argument("--list-sessions", action="store_true")
    result.add_argument("--plain", action="store_true", help="Disable colors and enhanced input")
    result.add_argument("--json", action="store_true", help="Stream one-shot task events on stdout as JSON Lines")
    result.add_argument("--no-update-check", action="store_true", help="Skip the startup update check")
    result.add_argument("--verbose", action="store_true", help="Show complete tool arguments and results")


class CommonHelp(argparse.HelpFormatter):
    """Keep expert switches parseable without listing them in the short help."""
    visible = frozenset("help help_all task prompt image workspace model resume trust ask read_only "
                        "clarify goal no_save plain verbose version".split())

    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, [a for a in actions if a.dest in self.visible], groups, prefix)

    def add_arguments(self, actions):
        super().add_arguments(a for a in actions if a.dest in self.visible)


class FullHelp(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        parser.formatter_class = argparse.HelpFormatter
        parser.print_help()
        parser.exit()


def parser(*, web=False):
    result = argparse.ArgumentParser(description="MiniAgent: lightweight terminal coding assistant",
                                     epilog="Local browser: miniagent web --help | Skills: miniagent skill --help")
    if not web:
        result.formatter_class = CommonHelp
        result.add_argument("--help-all", action=FullHelp, nargs=0, help="Show all options, including advanced settings")
        _terminal_options(result)
    else:
        result.set_defaults(task=None, prompt=None)
    result.add_argument("--vision", choices=("auto", "on", "off"), default="auto", help="Media input (auto enables audio on verified Astra Responses routes)")
    result.add_argument("--image-detail", choices=("auto", "high", "original"),
                        help="User image detail (original maps to high on Chat)")
    result.add_argument("--update-plan", action="store_true", help="Enable the update_plan tool for this run")
    result.add_argument("--enable-rag", action="store_true", help="Enable optional RAG / workspace document library features")
    result.add_argument("--search", action=argparse.BooleanOptionalAction,
                        help="Override saved web access for this run (default auto, native or Bing)")
    result.add_argument("-C", "--workspace", type=Path, default=Path.cwd(), help="Work in this directory")
    result.add_argument("--provider", choices=["deepseek", "openai"])
    result.add_argument("--api-mode", choices=API_MODES)
    result.add_argument("--grammar", dest="grammar_mode", choices=GRAMMAR_MODES,
                        help="Responses edit tools: auto (verified routes), on (try), off (JSON)")
    result.add_argument("--reasoning-effort", choices=EFFORTS)
    result.add_argument("--thinking-display", choices=DISPLAYS)
    result.add_argument("--search-mode", choices=SEARCH_MODES)
    result.add_argument("--model", help="Override the provider's model")
    result.add_argument("--base-url", help=f"Model API base URL (OpenAI-compatible default: {PROVIDERS['openai'][0]})")
    result.add_argument("--timeout", type=positive_int, default=120, help="HTTP timeout in seconds")
    result.add_argument("--max-rounds", type=positive_int, default=None,
                        help="Maximum model rounds per run (default: unlimited)")
    result.add_argument("--max-output-tokens", type=positive_int,
                        help="Output limit per request (default up to 32768, capped at half the context by default)")
    result.add_argument("--context-tokens", type=positive_int, default=CONTEXT_TOKENS, help="Context window in estimated tokens, default %(default)s")
    result.add_argument("--context-chars", type=positive_int, default=None, help="Legacy character-budget override; prefer --context-tokens")
    permissions = result.add_mutually_exclusive_group()
    permissions.add_argument("--trust", action="store_true", help="Approve commands and edits for this invocation")
    permissions.add_argument("--ask", action="store_true", help="Ask before each command and file edit (CLI defaults to trust, web to ask)")
    permissions.add_argument("--read-only", action="store_true", help="Allow inspection tools only; disable edits and shell commands")
    result.add_argument("--no-auto-skills", action="store_true", help="Only offer Skills explicitly named with $")
    result.add_argument("--no-save", action="store_true", help="Keep this session only in memory")
    access = result.add_mutually_exclusive_group()
    access.add_argument("--resume", nargs="?", const="latest", metavar="ID", help="Resume a session (default latest)")
    access.add_argument("--view", metavar="ID", help="Watch a saved session without taking its writer lock")
    result.add_argument("--phase-diagnostics", action="store_true", help="Show diagnostics for replies without phase signals")
    result.add_argument("--version", action="version", version=f"MiniAgent {__version__}")
    return result


def main(argv=None, *, link=None):
    background.configure_streams()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if sorted(arguments) == ["--verbose", "--version"]:
        from .updates import version_details
        print(f"MiniAgent {__version__}")
        print(version_details())
        return 0
    if arguments[:1] == ["skill"] and len(arguments) > 1:
        from .skill_admin import main as skill_main
        return skill_main(arguments[1:])
    if arguments and arguments[0] in {"login", "logout", "login-status"}:
        parser().error("ChatGPT login has been removed; use --provider openai --base-url URL and configure an API key")
    if arguments[:1] == ["web"]:
        from .web import main as web_main
        return web_main(arguments[1:])
    args = parse_options(arguments)
    if args.json:
        return events.run(args, run_application)
    if argv is None and background.can_launch(args):
        return background.launch(arguments, args.workspace)
    return run_application(args, link)


def run_application(args, link):
    mode = "read-only" if args.read_only else "ask" if args.ask else "trust"
    ui = Terminal(Redactor(), approval=mode, plain=args.plain, attachment=link)
    ui.detailed = args.verbose
    if any((args.task, args.prompt, args.goal, args.list_workspaces, args.list_sessions, args.list_skills)):
        ui.command_output_start = 0
    app, status = Application(args, ui), 1
    if link:
        ui.release = lambda: background.release_task(app)
    try:
        status = app.start()
    except reattach.Resumed:
        status = 0
    except IdleTimeout as error:
        status = 0 if app.idle_exit(error.draft) else 1
    except KeyboardInterrupt:
        ui.end_stream()
        ui.notice("已中断。", on_exit=True)
        status = 130
    except (APIError, ValueError, OSError, EOFError) as error:
        ui.error(str(error), on_exit=True)
    finally:
        app.close()
        if ui.attachment:
            ui.attachment.finish(status)
    return status


def parse_options(arguments, argparser=None):
    argparser = argparser or parser()
    args = argparser.parse_args(arguments)
    if args.view:
        args.resume = args.view
    if (args.view or getattr(args, "manager", False)) and (args.task or args.prompt):
        argparser.error("--view and --manager cannot run a task")
    if args.task and args.prompt:
        argparser.error("use either a positional task or --prompt")
    goal_commands.validate(argparser, args)
    events.validate(argparser, args)
    if args.context_chars is not None and args.context_chars < 16_000:
        argparser.error("--context-chars must be at least 16000")
    if args.context_tokens < 16_384:
        argparser.error("--context-tokens must be at least 16384")
    if args.max_output_tokens is None:
        args.max_output_tokens = min(DEFAULT_OUTPUT_TOKENS, args.context_tokens // 2)
    if args.max_output_tokens + 4096 >= args.context_tokens:
        argparser.error("--max-output-tokens must leave room for input and 4096 reserved tokens")
    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        argparser.error("workspace must be an existing directory")
    args.workspace = workspace
    return args


class Application:
    """Own the active session, connection and process lifetime."""

    def __init__(self, args, ui):
        self.args, self.workspace, self.ui = args, args.workspace, ui
        self.session = self.processes = self.key = None
        self.connected = False
        self.interactive = False
        self.clarify_next = getattr(args, "clarify", False)
        self.pending_images = []
        self.manager = SessionManager(self)
        self.policy = None
        self.exit_reason = "normal_exit"
        self.closed = False
        self._model_cache = ModelCache()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if getattr(self, "agent", None) is not None and hasattr(self.agent.client, "close"):
                self.agent.client.close()
            if self.processes is not None:
                self.processes.close()
        finally:
            if self.policy:
                self.policy.close()
                if self.policy.hangup:
                    self.exit_reason = "terminal_disconnected"
            try:
                if self.session is not None:
                    self.close_session()
            finally:
                self.ui.close()

    def close_session(self):
        self.manager.cancel_title()
        session = self.session
        try:
            session.flush()
            if session.messages or self.exit_reason != "normal_exit":
                fields = {"saved": bool(session.enabled and session.messages and not session.viewer)}
                if self.exit_reason == "idle_exit":
                    fields["idle_seconds"] = self.policy.timeout
                log_event(session, self.exit_reason, **fields)
        except (OSError, ValueError):
            log_event(session, "save_failed")
            raise
        finally:
            session.close()

    def start(self):
        args, ui = self.args, self.ui
        if args.list_workspaces:
            commands.show_workspaces(ui)
            return 0
        self.skills = SkillLibrary(self.workspace, auto=not args.no_auto_skills)
        commands.skill_errors(ui, self.skills)
        if args.list_skills:
            commands.show_skills(ui, self.skills)
            return 0
        self.configure()
        if args.list_sessions:
            commands.show_sessions(ui, self.session)
            return 0
        return self.start_terminal()

    def configure(self):
        args = self.args
        self.preferences = Preferences()
        self.ui.markdown_mode = self.preferences.data.get('terminal', {}).get('markdown_mode', 'basic')
        args.search = self.preferences.search_enabled(args.search)
        self.config = self.preferences.config(provider=args.provider, model=args.model,
                                              base_url=args.base_url, timeout=args.timeout)
        self.config = self.overrides(self.config)
        self.session = Session(self.workspace, self.config.provider, self.config.model, save=not args.no_save)

    def overrides(self, config):
        fields = ("api_mode", "reasoning_effort", "thinking_display", "search_mode", "grammar_mode", "image_detail")
        values = {key: getattr(self.args, key) for key in fields if getattr(self.args, key)}
        return replace(config, max_tokens=self.args.max_output_tokens, **values)

    def start_terminal(self):
        args, ui = self.args, self.ui
        self.configure_terminal()
        self.update_header()
        ui.notice("/model 切换来源、网关和模型 · /settings 配置密钥与偏好 · /search 联网 · / 查看命令")
        ui.mark_startup()
        task = args.prompt or args.task
        interactive = not task and not args.goal and ui.tty
        selected = self.initial_source() if interactive and not (args.resume or args.manager) else None
        self.initialize(interactive)
        commands.startup_notices(self)
        if selected:
            try:
                self.connect()
                self.change_model("", startup=True)
            except (APIError, ValueError, OSError, EOFError) as error:
                ui.error(str(error))
        self._model_cache.start_background_tasks(self, interactive)
        if args.manager:
            self.manager.menu()
        self.queue_files(args.image)
        if task or args.goal:
            return 0 if self.run_task(task, interactive=False, goal=args.goal) else 1
        return self.interact()

    def configure_terminal(self):
        args = self.args
        if not self.ui.editor or args.prompt or args.task or args.goal or not (self.ui.attachment or sys.stdout.isatty()):
            return
        settings = self.preferences.data.get("terminal", {})
        minutes = settings.get("idle_timeout", 30)
        interval = settings.get("heartbeat", 15)
        self.policy = self.ui.policy = TerminalPolicy(
            self, minutes if args.idle_timeout is None else args.idle_timeout,
            interval if args.heartbeat is None else args.heartbeat,
            args.disconnect or settings.get("disconnect", "save"))
        self.policy.install()

    def idle_exit(self, draft=""):
        session = self.session
        try:
            if session.enabled and not session.viewer and session.messages:
                self.manager.prepare_write()
                if draft.strip() and not draft.lstrip().startswith("/"):
                    session.data["draft"] = self.redact(draft)
                session.data.update(closed_at=now(), exit_reason="idle_exit")
                session.save(preserve_time=True)
                self.ui.notice(f"终端断连超时，已保存。恢复：miniagent --resume {session.data['id']}")
            else:
                self.ui.notice("终端断连超时，退出终端。")
            self.exit_reason = "idle_exit"
            return True
        except (OSError, ValueError) as error:
            log_event(session, "save_failed")
            self.ui.error(f"保存失败，保留终端：{error}")
            self.ui.draft = draft
            self.policy.expired = False
            self.policy.touch()
            return False

    def queue_files(self, paths):
        for path in paths:
            self.add_images([images.read_image(self.agent.tools._path(path))])

    def add_images(self, batch):
        images.require_media(self.config, self.args.vision, batch)
        if len(self.pending_images) + len(batch) > images.MAX_IMAGES:
            raise ValueError("每次最多附加 4 个附件。")
        self.pending_images.extend(batch)
        self.ui.notice(f"待发送 {len(self.pending_images)} 个附件，下条新任务发送。/image clear 可移除。")

    def initial_source(self):
        args = self.args
        if args.provider is not None or args.model is not None or args.base_url is not None or any(
                (args.api_mode, args.reasoning_effort, args.thinking_display, args.search_mode)):
            return None
        if reuse_source(self):
            return None
        selected = select_source(self.ui, self.preferences, self.config)
        if selected:
            self.preferences.save(selected)
            self.config = replace(selected, max_tokens=args.max_output_tokens)
            self.session.data.update(provider=selected.provider, model=selected.model)
            self.update_header()
        return selected

    def update_header(self):
        model = self.config.model
        if self.config.reasoning_effort != "auto":
            model += " · " + self.config.reasoning_effort
        if self.session.viewer:
            role = '共享输入' if self.session.follow_busy else '只读查看 /takeover'
            model = f"{self.session.data.get('model')} · {role}"
        self.ui.set_header(self.workspace, self.config.provider, model, save=not self.args.no_save,
                           session_title=self.session.data.get("title"))

    def initialize(self, interactive, *, saved_only=False):
        self.interactive = interactive
        ui, args = self.ui, self.args
        self.fixed = fixed_messages(self.workspace)
        try:
            self.exa_key = load_exa_key()
        except (ValueError, OSError):
            self.exa_key = None
            ui.notice("无法读取 Exa 密钥，请检查 EXA_API_KEY 或在 /settings 重新设置。")
        self.redact = ui.redact = self.session.redact = Redactor(self.exa_key)
        self.saved_only = saved_only
        if args.resume:
            self.load(args.resume, initial=True, view=bool(args.view))
        if saved_only:
            self.key = load_saved_api_key(self.config, self.workspace, import_legacy=False)
            self.connected = self.key is not None
        elif not interactive and not (self.session.viewer or args.manager):
            self.key = load_api_key(self.config, self.workspace,
                                    prompt=(lambda label: ui.ask(label, secret=True)) if ui.editor else None)
            self.connected = True
        self.redact.add(self.key)
        self.known_models = model_menu(self.config)
        if ui.completer is not None:
            commands.bind_completer(self, ui.completer)
        self.bind_agent()
        if args.resume:
            self._show_restored(initial=True)

    def bind_agent(self):
        args, ui = self.args, self.ui
        if self.processes is not None:
            self.processes.close()
            ui.approval_rules.clear()
        ui.sync_viewer = self.manager.sync
        ui.running_command = lambda text: commands.running(self, text)
        if ui.editor and self.session.enabled and not (args.prompt or args.task or getattr(args, "goal", False)):
            self.session.on_message = self.manager.update_title
        ui.thinking_display = self.config.thinking_display
        self.processes = ProcessManager(self.workspace, ui.approve, self.redact, secrets=(self.key, self.exa_key))
        ui.sudo = self.processes.sudo
        registry = ToolRegistry
        if rag.is_enabled(args.enable_rag):
            from .rag.tools import CorpusTools
            registry = CorpusTools
        tools = registry(self.workspace, self.processes, ui.approve, self.redact, lambda: ui.approval,
                         skills=self.skills)
        tools.update_plan_enabled = args.update_plan
        if ui.completer is not None:
            ui.completer.set_commands(rag_enabled=tools.rag_enabled)
        tools.search_enabled, tools.exa_key = args.search, self.exa_key
        tools.search_mode = self.config.search_mode
        tools.search_notice = ui.notice
        tools.native_search_client = lambda: self.agent.client
        self.pending_images.clear()
        self.agent = Agent(self.make_client(self.config), self.session, tools, self.redact.value(self.fixed),
                           ui, args.max_rounds, args.context_chars, args.context_tokens,
                           phase_diagnostics=args.phase_diagnostics)
        self.agent.vision = self.args.vision
        profiles.bind(self, refresh_skills=False)
        ui.goal_provider = lambda: goals.progress(self.session)
        ui.context_provider = self.agent.context_usage
        ui.window_provider = lambda: self.agent.context_tokens if self.agent.context_chars is None else None
        ui.compaction_count = lambda: window_usage.count(self.session.data)
        ui.usage_provider = lambda: self.session.data["usage"]
        ui.turn_usage_provider = lambda: window_usage.active_turn(self.session.data)

    def _session_config(self, initial):
        data, args = self.session.data, self.args
        provider = data.get("provider")
        if provider == "custom":
            provider = "openai"
        if not isinstance(provider, str) or provider not in PROVIDERS:
            return self.config
        if initial and args.provider and args.provider != provider:
            return self.config
        model = args.model if initial and args.model else data.get("model")
        if not isinstance(model, str) or not model or any(c.isspace() for c in model):
            return self.config
        return self._restore_model(provider, model, initial)

    def sync_config(self):
        config = self._session_config(initial=False)
        if config.provider != self.config.provider:
            self.key, self.connected = None, False
        if (config.provider, config.model) != (self.config.provider, self.config.model):
            self.config = config
            self.agent.client = self.make_client(config)
            self.known_models = model_menu(config)
            if self.saved_only:
                self.connect(saved_only=True)
        self.session.data.update(provider=self.config.provider, model=self.config.model)
        profiles.bind(self)
        self.update_header()

    def model_config(self, model, effort=None):
        if not effort:
            effort = (self.config.reasoning_effort if model == self.config.model
                      else self.preferences.effort(self.config.provider, model))
        return replace(self.config, model=model, reasoning_effort=effort)

    def _restore_model(self, provider, model, initial):
        args = self.args
        if provider == self.config.provider:
            return self.model_config(model, args.reasoning_effort if initial else None)
        config = self.preferences.config(provider=provider, model=model, timeout=args.timeout,
                                         base_url=args.base_url if initial else None)
        return self.overrides(config) if initial else replace(config, max_tokens=args.max_output_tokens,
            grammar_mode=self.config.grammar_mode, image_detail=self.config.image_detail)

    def load(self, name, *, initial=False, view=False, takeover=False):
        if view and not initial and any(not j["complete"] for j in self.processes.list_jobs()):
            raise ValueError("请先完成或停止当前后台进程。")
        self.session.load(name, save_current=not initial, view=view, follow_busy=not takeover)
        reattach.resume(self)
        self.manager.cancel_title()
        self.manager.last, self.manager.next_poll = None, 0
        self.ui.draft = ""
        if self.session.viewer:
            log_event(self.session, "viewer_attached")
        else:
            self.ui.draft = self.session.data.get("draft", "")
            if self.ui.editor:
                self.session.data.pop("draft", None)
            event = "session_recovered" if self.session.data["status"] == "interrupted" else "session_resumed"
            log_event(self.session, "control_acquired" if takeover else event)
        config = self._session_config(initial)
        if config.provider != self.config.provider:
            self.key, self.connected = None, False
        self.config = config
        self.update_header()
        if not self.session.viewer:
            self.session.data.update(provider=self.config.provider, model=self.config.model)
        if not initial:
            self.known_models = model_menu(config)
            self.bind_agent()
            if self.saved_only and not self.connected:
                self.connect(saved_only=True)
            self._show_restored(initial=False)

    def _show_restored(self, *, initial):
        self.ui.restore(self.session.messages, self.session.data)
        if self.session.viewer:
            note = '共享跟进 · 可向同权限的前台任务追加文本，审批留在执行窗口' if self.session.follow_busy else '只读查看 · /takeover 尝试接管'
            self.ui.notice(f"{self.session.data['id']} · {note}")
            return
        note = "后台任务不跨进程恢复。" if initial else "等待新指令，不自动执行历史操作。"
        self.ui.notice(f"已恢复 {self.session.data['id']}；{note}")

    def new_session(self, *, provider=None, clear=False):
        fixed = fixed_messages(self.workspace)
        self.manager.close_for_switch()
        self.fixed = fixed
        self.ui.draft = ""
        if provider:
            self.config, self.key, self.connected = replace(provider, max_tokens=self.args.max_output_tokens), None, False
            self.known_models = model_menu(provider)
            self.update_header()
        self.session = Session(self.workspace, self.config.provider, self.config.model,
                               save=not self.args.no_save, redact=self.redact)
        self.update_header()
        self.bind_agent()
        self.ui.clear_history(clear_screen=clear)
        if provider:
            self.ui.notice(f"已切换来源: {provider.provider}/{provider.model}；已新建会话，下次请求时验证凭据。")
        else:
            self.ui.notice("已新建会话，旧会话可通过 /resume 恢复。" if self.session.enabled else "已新建内存会话。")

    def make_client(self, config):
        client = DisconnectedClient(config) if self.key is None else ChatClient(config, self.key)
        client.notice = self.ui.notice
        client.record_traffic = self.session.record_traffic
        client.persistent_reconnect = (self.interactive or self.args.goal) and config.max_retries > 0
        if self.ui.editor is not None:
            client.activity = self.ui.activity
        client.ask_mode = lambda: self.ui.approval == "ask"
        return client

    def connect(self, edit=False, *, saved_only=False):
        if self.connected and not edit:
            return
        if saved_only:
            key = load_saved_api_key(self.config, self.workspace, import_legacy=not self.saved_only)
            if key is None:
                return
            self.redact.add(key)
        else:
            key = credentials(self.ui, self.config, self.workspace, self.redact, edit=edit)
        self.key = key
        self.agent.client = self.make_client(self.config)
        self.agent.fixed = profiles.fixed(self)
        self.connected = True

    def refresh_models(self, *, force=False):
        self._model_cache.refresh(self, force=force)

    def change_model(self, model, *, startup=False):
        model, _, effort = model.partition(" ")
        force_refresh = model == "refresh" and not effort
        if not model or force_refresh:
            picked = commands.model_picker(self, force=force_refresh, allow_source=not startup)
            if not picked:
                return
            model, effort = picked
        else:
            model, effort = resolve_model_argument(self.config, self.known_models, model, effort)
        config = self.model_config(model, effort)
        client = self.make_client(config)
        if hasattr(self.agent.client, "handoff_pool"):
            self.agent.client.handoff_pool(client)
        self.preferences.save(config)
        self.config, self.agent.client = config, client
        self.update_header()
        self.session.data.update(provider=config.provider, model=model)
        if not startup:
            self.session.save()
            detail = f" · 思考 {config.reasoning_effort}" if config.reasoning_effort != "auto" else ""
            self.ui.notice(f"已切换模型: {config.provider}/{model}{detail}；对话上下文保留。")

    def set_mode(self, **changes):
        config = replace(self.config, **changes)
        if "search_mode" not in changes:
            self.preferences.save(config)
        self.config = config
        self.agent.client = self.make_client(config)
        self.agent.tools.search_mode = config.search_mode
        self.ui.thinking_display = config.thinking_display

    def run_task(self, prompt=None, *, interactive=True, goal=False):
        self.manager.prepare_write()
        if prompt is not None and not prompt.strip():
            return False
        self.connect()
        if prompt and self.clarify_next:
            from .clarification import clarify_task
            self.clarify_next = False
            prompt = clarify_task(self, prompt)
            if prompt is None:
                return False
        attachments = ()
        if self.pending_images and prompt and not isinstance(prompt, MediaPrompt):
            images.require_images(self.config, self.args.vision)
            attachments, self.pending_images = self.pending_images, []
        goal = goal or (prompt is None and goals.continuing(self.agent))
        if stream := getattr(self.args, "events", None):
            stream.start(self.session, goal)
        def action():
            options = dict(interactive=interactive and self.ui.tty, attachments=attachments)
            with receiving(self):
                return goals.pursue(self.agent, prompt, **options) if goal else self.agent.run(prompt, **options)
        result = self.ui.run_action(action,
                                    client=self.agent.client, processes=self.processes, allow_input=True)
        self.skills.refresh()
        return result

    def handle_input(self, prompt):
        self.manager.apply_title()
        if not prompt:
            return False
        if prompt.startswith("/"):
            return commands.dispatch(self, prompt)
        if isinstance(prompt, MediaPrompt):
            self.run_task(prompt)
            return False
        if self.manager.forward_if_busy(prompt):
            return False
        self.run_task(None if prompt.strip() == '继续' and self.agent.can_continue else prompt)
        return False

    def interrupted(self):
        if self.policy and self.policy.expired:
            return self.idle_exit()
        if self.policy and self.policy.hangup:
            return True
        if self.ui.exit_requested:
            self.session.flush()
            return True
        commands.show_stop(self, paused=False)
        return False

    def interact(self):
        ui = self.ui
        while not (ui.detached or ui.exit_requested):
            try:
                try:
                    try:
                        self.manager.idle()
                    except (OSError, ValueError) as error:
                        ui.error(f"会话未释放：{error}")
                    prompt = ui.read()
                except KeyboardInterrupt:
                    # Cancelling input is separate from cancelling running work.
                    continue
                if self.handle_input(prompt):
                    break
            except IdleTimeout as error:
                if self.idle_exit(error.draft):
                    break
            except TurnPaused:
                commands.show_stop(self, paused=True)
            except KeyboardInterrupt:
                if self.interrupted():
                    break
            except EOFError:
                self.session.flush()
                ui.print()
                break
            except (APIError, ValueError, OSError) as error:
                ui.error(str(error))
                if self.policy and self.policy.hangup:
                    break
        return 0
