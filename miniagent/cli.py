"""CLI wiring and interactive connection settings."""

import argparse
import os
import sys
from dataclasses import replace
from pathlib import Path

from . import __version__
from .api import APIError, ChatClient
from .config import (CLIPROXY_OPUS_MODEL, GEMINI_MODELS, GPT_62_MODELS, GPT_MODELS,
                     LEGACY_GEMINI_MODELS, LEGACY_MODELS, PROVIDERS, Preferences,
                     load_api_key, load_exa_key, load_saved_api_key)
from .settings import select_source, credentials, DisconnectedClient
from .context import fixed_messages
from .core import Agent
from .budget import CONTEXT_TOKENS
from .processes import ProcessManager
from .security import Redactor
from .sessions import Session
from .skills import SkillLibrary
from .tools import ToolRegistry
from .ui import Terminal
from . import commands, images


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _terminal_options(result):
    result.add_argument("task", nargs="?", help="Run one task and exit")
    result.add_argument("-p", "--prompt", help="Run one task and exit (alternative to positional task)")
    result.add_argument("-i", "--image", "--media", action="append", default=[], metavar="PATH",
                        help="Attach a workspace image, audio or video file to the next task (repeat up to four times)")
    result.add_argument("--list-skills", action="store_true", help="List available Skills and exit")
    result.add_argument("--list-workspaces", action="store_true", help="List stored workspace paths and session counts")
    result.add_argument("--list-sessions", action="store_true")
    result.add_argument("--plain", action="store_true", help="Disable colors and enhanced input")
    result.add_argument("--no-update-check", action="store_true", help="Skip the startup update check")
    result.add_argument("--verbose", action="store_true", help="Show complete tool arguments and results")


def parser(*, web=False):
    result = argparse.ArgumentParser(description="MiniAgent: lightweight terminal coding assistant",
                                     epilog="Local browser: miniagent web --help | Skills: miniagent skill --help")
    if not web:
        _terminal_options(result)
    else:
        result.set_defaults(task=None, prompt=None)
    result.add_argument("--vision", choices=("auto", "on", "off"), default="auto", help="Media input (audio/video require on and compatible Chat API)")
    result.add_argument("--search", action=argparse.BooleanOptionalAction, default=False,
                        help="Enable public web reads and search (Bing by default, Exa with key)")
    result.add_argument("-C", "--workspace", type=Path, default=Path.cwd())
    result.add_argument("--provider", choices=["deepseek", "openai"])
    result.add_argument("--model", help="Override the provider's model")
    result.add_argument("--base-url", help=f"Model API base URL (OpenAI-compatible default: {PROVIDERS['openai'][0]})")
    result.add_argument("--timeout", type=positive_int, default=120, help="HTTP timeout in seconds")
    result.add_argument("--max-rounds", type=positive_int, default=40)
    result.add_argument("--context-tokens", type=positive_int, default=CONTEXT_TOKENS, help="Context window in estimated tokens, default 256000")
    result.add_argument("--context-chars", type=positive_int, default=None, help="Legacy character-budget override; prefer --context-tokens")
    permissions = result.add_mutually_exclusive_group()
    permissions.add_argument("--trust", action="store_true", help="Approve commands and edits for this invocation")
    permissions.add_argument("--ask", action="store_true", help="Ask before each command and file edit (CLI defaults to trust, web to ask)")
    permissions.add_argument("--read-only", action="store_true", help="Allow inspection tools only; disable edits and shell commands")
    result.add_argument("--no-auto-skills", action="store_true", help="Only offer Skills explicitly named with $")
    result.add_argument("--no-save", action="store_true", help="Keep this session only in memory")
    result.add_argument("--resume", nargs="?", const="latest", metavar="ID")
    result.add_argument("--phase-diagnostics", action="store_true", help="Show diagnostics for replies without phase signals")
    result.add_argument("--version", action="version", version=f"MiniAgent {__version__}")
    return result


def main(argv=None):
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["skill"] and len(arguments) > 1:
        from .skill_admin import main as skill_main
        return skill_main(arguments[1:])
    if arguments and arguments[0] in {"login", "logout", "login-status"}:
        parser().error("ChatGPT login has been removed; use --provider openai --base-url URL and configure an API key")
    if arguments[:1] == ["web"]:
        from .web import main as web_main
        return web_main(arguments[1:])
    args = parse_options(arguments)
    ui = Terminal(Redactor(), approval="read-only" if args.read_only else "ask" if args.ask else "trust", plain=args.plain)
    ui.detailed = args.verbose
    app = Application(args, ui)
    try:
        return app.start()
    except KeyboardInterrupt:
        ui.end_stream()
        ui.notice("已中断。")
        return 130
    except (APIError, ValueError, OSError, EOFError) as error:
        ui.error(str(error))
        return 1
    finally:
        app.close()


def parse_options(arguments, argparser=None):
    argparser = argparser or parser()
    args = argparser.parse_args(arguments)
    if args.task and args.prompt:
        argparser.error("use either a positional task or --prompt")
    if args.context_chars is not None and args.context_chars < 16_000:
        argparser.error("--context-chars must be at least 16000")
    if args.context_tokens < 16_384:
        argparser.error("--context-tokens must be at least 16384")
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
        self.pending_images = []

    def close(self):
        try:
            if self.processes is not None:
                self.processes.close()
        finally:
            if self.session is not None:
                self.session.close()
            self.ui.close()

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
        self.config = self.preferences.config(provider=args.provider, model=args.model,
                                              base_url=args.base_url, timeout=args.timeout)
        self.session = Session(self.workspace, self.config.provider, self.config.model, save=not args.no_save)

    def start_terminal(self):
        args, ui = self.args, self.ui
        self.update_header()
        ui.notice("/settings 配置 URL 和 API key · /model 切换模型 · / 查看命令")
        task = args.prompt or args.task
        interactive = not task and ui.tty
        if interactive and not args.no_update_check:
            from .updates import check_for_update
            if check_for_update(ui):
                return 0
        selected = self.initial_source() if interactive else None
        self.initialize(interactive)
        if selected:
            try:
                self.connect()
                self.change_model("", announce=False)
            except (APIError, ValueError, OSError, EOFError) as error:
                ui.error(str(error))
        self.queue_files(args.image)
        if task:
            return 0 if self.run_task(task, interactive=False) else 1
        return self.interact()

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
        if args.provider is not None or args.model is not None or args.base_url is not None:
            return None
        selected = select_source(self.ui, self.preferences, self.config)
        if selected:
            self.preferences.save(selected)
            self.config = selected
            self.session.data.update(provider=selected.provider, model=selected.model)
            self.update_header()
        return selected

    def update_header(self):
        self.ui.set_header(self.workspace, self.config.provider, self.config.model, save=not self.args.no_save)

    def initialize(self, interactive, *, saved_only=False):
        ui, args = self.ui, self.args
        self.fixed = fixed_messages(self.workspace)
        try:
            self.exa_key = load_exa_key()
        except (ValueError, OSError):
            self.exa_key = None
            ui.notice("无法读取 Exa 密钥，请检查 EXA_API_KEY 或在 /settings 重新设置。")
        self.redact = ui.redact = self.session.redact = Redactor(self.exa_key)
        if args.search and not self.exa_key:
            ui.notice("已启用 Bing 搜索和公开网页读取。")
        if saved_only:
            self.key = load_saved_api_key(self.config, self.workspace, import_legacy=False)
            self.connected = self.key is not None
        elif not interactive:
            self.key = load_api_key(self.config, self.workspace,
                                    prompt=(lambda label: ui.ask(label, secret=True)) if ui.editor else None)
            self.connected = True
        self.redact.add(self.key)
        self.known_models = default_models(self.config)
        if ui.completer is not None:
            ui.completer.skill_choices = self.skills.list
            ui.completer.choices["model"] = lambda: self.known_models
            ui.completer.choices["resume"] = lambda: ["latest", *[item["id"] for item in self.session.list_saved()[:30]]]
        if args.resume:
            self.load(args.resume, initial=True)
        self.bind_agent()

    def bind_agent(self):
        args, ui = self.args, self.ui
        if self.processes is not None:
            self.processes.close()
            ui.approval_rules.clear()
        self.processes = ProcessManager(self.workspace, ui.approve, self.redact, secrets=(self.key, self.exa_key))
        tools = ToolRegistry(self.workspace, self.processes, ui.approve, self.redact, lambda: ui.approval,
                             skills=self.skills)
        tools.search_enabled, tools.exa_key = args.search, self.exa_key
        self.pending_images.clear()
        self.agent = Agent(self.make_client(self.config), self.session, tools, self.redact.value(self.fixed),
                           ui, args.max_rounds, args.context_chars, args.context_tokens,
                           phase_diagnostics=args.phase_diagnostics)
        self.agent.vision = self.args.vision
        ui.context_provider = self.agent.context_usage
        ui.threshold_provider = lambda: self.agent.compaction_threshold() if self.agent.context_chars is None else None
        ui.usage_provider = lambda: self.session.data["usage"]
        ui.turn_usage_provider = lambda: self.session.data.get("turn_usage", {}).get(
            str((self.session.data.get("active_turn") or {}).get("start")))

    def load(self, name, *, initial=False):
        self.session.load(name, save_current=not initial)
        self.session.data.update(provider=self.config.provider, model=self.config.model)
        self.session.save()
        if not initial:
            self.bind_agent()
        self.ui.restore(self.session.messages, self.session.data)
        note = "后台任务不跨进程恢复。" if initial else "等待新指令，不自动执行历史操作。"
        self.ui.notice(f"已恢复 {self.session.data['id']}；{note}")

    def new_session(self, *, provider=None, clear=False):
        self.session.save()
        self.session.close()
        if provider:
            self.config, self.key, self.connected = provider, None, False
            self.known_models = default_models(provider)
            self.update_header()
        self.session = Session(self.workspace, self.config.provider, self.config.model,
                               save=not self.args.no_save, redact=self.redact)
        self.bind_agent()
        self.ui.clear_history(clear_screen=clear)
        if provider:
            self.ui.notice(f"已切换来源: {provider.provider}/{provider.model}；已新建会话，下次请求时验证凭据。")
        else:
            self.ui.notice("已新建会话，旧会话可通过 /resume 恢复。" if self.session.enabled else "已新建内存会话。")

    def make_client(self, config):
        return DisconnectedClient(config) if self.key is None else ChatClient(config, self.key)

    def connect(self, edit=False, *, saved_only=False):
        if self.connected and not edit:
            return
        if saved_only:
            key = load_saved_api_key(self.config, self.workspace)
            if key is None:
                return
            self.redact.add(key)
        else:
            key = credentials(self.ui, self.config, self.workspace, self.redact, edit=edit)
        self.key = key
        self.agent.client = self.make_client(self.config)
        self.agent.fixed = self.redact.value(self.fixed)
        self.connected = True

    def refresh_models(self):
        config, ui = self.config, self.ui
        try:
            self.connect(saved_only=config.provider == "openai")
            if self.connected:
                client = self.agent.client
                available = ui.run_action(client.list_models, client=client)
                preferred = [name for name in preferred_models(config) if name in available]
                self.known_models = order_models([config.model, *preferred, *available], preferred, config.model)
        except (APIError, ValueError, OSError) as error:
            ui.notice(f"未能获取模型列表：{error}；可手动输入模型名称。")

    def change_model(self, model, *, announce=True):
        if not model:
            self.refresh_models()
            model = choose_model(self.ui, self.config, self.known_models)
            if not model:
                return
        config = replace(self.config, model=model)
        client = self.make_client(config)
        self.preferences.save(config)
        self.config, self.agent.client = config, client
        self.update_header()
        if model not in self.known_models:
            self.known_models.append(model)
        self.session.data.update(provider=config.provider, model=model)
        if announce:
            self.session.save()
            self.ui.notice(f"已切换模型: {config.provider}/{model}；对话上下文保留。")

    def run_task(self, prompt=None, *, interactive=True):
        self.connect()
        attachments = ()
        if self.pending_images and prompt:
            images.require_images(self.config, self.args.vision)
            attachments, self.pending_images = self.pending_images, []
        result = self.ui.run_action(lambda: self.agent.run(prompt, interactive=interactive and self.ui.tty,
                                                          attachments=attachments),
                                    client=self.agent.client, processes=self.processes, allow_input=True)
        self.skills.refresh()
        return result

    def interact(self):
        ui = self.ui
        while True:
            try:
                try:
                    prompt = ui.read()
                except KeyboardInterrupt:
                    # Cancelling input is separate from cancelling running work.
                    continue
                if not prompt:
                    continue
                if prompt.strip() == "继续" and self.agent.can_continue:
                    prompt = "/continue"
                if prompt.startswith("/"):
                    if commands.dispatch(self, prompt):
                        break
                else:
                    self.run_task(prompt)
            except KeyboardInterrupt:
                ui.end_stream()
                self.processes.cancel_all()
                ui.notice("当前工作已中断；输入 /continue 可继续任务。" if self.agent.can_continue
                          else "当前工作已中断；可以继续输入。")
            except EOFError:
                self.session.save()
                ui.print()
                break
            except (APIError, ValueError, OSError) as error:
                ui.error(str(error))
        return 0


def preferred_models(config):
    if config.provider != "openai":
        return ()
    if config.endpoint.removesuffix("/chat/completions").removesuffix("/responses") == PROVIDERS["openai"][0]:
        return (*GPT_62_MODELS, CLIPROXY_OPUS_MODEL, *GEMINI_MODELS)
    return (*GPT_62_MODELS, *GEMINI_MODELS)


def default_models(config):
    candidates = ((*GEMINI_MODELS, *LEGACY_GEMINI_MODELS, *GPT_MODELS)
                  if config.provider == "openai" else ())
    preferred = preferred_models(config)
    return order_models([config.model, *preferred, *candidates], preferred, config.model)


def order_models(models, preferred=(), current=None):
    """Keep the current and preferred models first; push known legacy models last."""
    unique = list(dict.fromkeys(name for name in models if name))
    front = [name for name in (current, *preferred) if name in unique]
    front = list(dict.fromkeys(front))
    rest = [name for name in unique if name not in front]
    rest.sort(key=lambda name: name in LEGACY_MODELS)
    return [*front, *rest]


def choose_model(ui, config, known_models):
    manual = "__miniagent_manual_model__"
    options = [(name, name + ("（当前）" if name == config.model else "")) for name in known_models]
    options.append((manual, "输入其他模型名称…"))
    choice = ui.choose(f"模型 · {config.provider}", options)
    return ui.ask("模型名称") if choice == manual else choice
