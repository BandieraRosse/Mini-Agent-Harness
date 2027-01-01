"""Local browser adapter. One Application, one active turn, no arbitrary RPC."""
import base64
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import commands, images
from .panels import is_panel
from .cli import Application, parser, parse_options
from .compact_display import CompactRecord
from .presentation import ToolRecord, tool_fragments
from .security import Redactor
from .skills import SkillLibrary
from .transcript import SummaryRecord, TextRecord
from .ui import Terminal


class BrowserUI(Terminal):
    browser = True
    preview = True

    def __init__(self, approval):
        super().__init__(Redactor(), approval=approval, plain=True)
        self.tty = False
        self.revision = 0

    def _write(self, fragments):
        pass  # Use the shared transcript records, never stdout.

    def _changed(self):
        with self._lock:
            self.revision += 1

    def run_action(self, action, *, client=None, processes=None, allow_input=False):
        return self.interactive_action(action, client, processes, False, lambda: None)

    def approve(self, operation, details):
        self.check_cancelled()
        if self.approval != "ask":
            return self.approval == "trust"
        return self.request_approval(self._safe(details))

    def decide(self, data):
        with self._lock:
            request = self._approval
            if not request or not request.get("id") or request.get("id") != data.get("id") or type(data.get("allow")) is not bool:
                raise ValueError("审批已失效")
            request["allowed"] = data["allow"]
            self._approval = None
            request["event"].set()
            self._changed()

    def record(self, event):
        if isinstance(event, TextRecord):
            kind = "assistant" if event.markdown else event.style or "notice"
            row = dict(kind=kind, text=event.text.strip(), tokens=event.body_tokens)
            if event.markdown and event is not self.stream_record:
                row["fragments"] = list(event.render(enhanced=True, width=96, markdown_mode=self.markdown_mode))
            return row
        if isinstance(event, CompactRecord):
            text = self._safe("".join(t for _, t in event.fragments(True, 116, panels=False))).strip()
            panels = [{"key": key, "title": title, "body": self._safe("".join(t for _, t in render(116))).strip()}
                      for key, title, render in event.panels()] if event.done else []
            return dict(kind="compact", text=text, panels=panels)
        if isinstance(event, ToolRecord):
            parts = tool_fragments(event, True, width=116, interactive=False)
            text = self._safe("".join(t for _, t in parts)).strip()
            return dict(kind="tool", text=text, name=event.name)
        return self._info(event)

    def _info(self, event):
        if isinstance(event, SummaryRecord):
            return dict(kind="summary", expanded=event.expanded, text=self._safe("".join(t for _, t in event.fragments(True))).strip())
        return dict(kind="info", text=self._safe("".join(t for _, t in self._event_parts(event, 116))).strip())

    def transcript(self, start=0):
        # Detailed command rows show the original result, not merged poll output.
        rows = [self.record(e) for e in self.events[start:]
                if not getattr(e, "compact_hidden", False) or isinstance(e, ToolRecord) and e.linked_poll]
        approval = None
        if request := self._approval:
            approval = dict(id=request.setdefault("id", secrets.token_hex(12)), details=request["details"])
        return dict(events=rows, approval=approval, thinking=self.thinking, cancellable=bool(self._cancel))


def attachments(data):
    batch = data.get("files", [])
    if not isinstance(batch, list) or len(batch) > images.MAX_IMAGES:
        raise ValueError("每次最多 4 个附件")
    if not all(isinstance(item, str) for item in batch):
        raise ValueError("附件格式错误")
    return [base64.b64decode(item, validate=True) for item in batch]


LOCAL = {"/view", "/takeover", "/detach", "/rename", "/archive", "/api", "/thinking", "/search", "/new", "/logs", "/status", "/usage", "/stats", "/sessions", "/save", "/resume", "/cancel", "/jobs"} | set(commands.management.ACTIONS)
LOCAL.update(commands.TITLES, commands.management.RAG_COMMANDS)
TASKS = {"/continue", "/compact"}


class Workspace:
    def __init__(self, args):
        self.ui = BrowserUI("read-only" if args.read_only else "trust" if args.trust else "ask")
        self.app = app = Application(args, self.ui)
        self.worker = None
        self.busy = False
        self.base_revision = self.base_events = 0
        try:
            app.skills = SkillLibrary(args.workspace, auto=not args.no_auto_skills)
            app.configure()
            app.initialize(True, saved_only=True)
            app.manager.idle()
            self.refresh()
        except BaseException:
            app.close()
            raise

    def refresh(self):
        app = self.app
        session = app.session
        menu = commands.menu_names(app) | {"usage"}
        shortcuts = ["/" + name for name in ("status", "skills", "usage", "compact", "jobs", "continue", "takeover")
                     if name in menu and "/" + name in LOCAL | TASKS]
        self.meta = dict(workspace=str(app.workspace), model=app.config.model, provider=app.config.provider,
                         shortcuts=shortcuts,
                         agent=session.data.get("agent_profile"),
                         permission=self.ui.approval, save=session.enabled, connected=app.connected,
                         search=app.config.search_mode if app.args.search else None,
                         effort=app.config.reasoning_effort,
                         session=session.data["id"], status=session.data["status"], sessions=session.list_saved(),
                         context=app.agent.context_usage(), compactions=self.ui.compaction_count(),
                         stats=self.ui.statistics(include_compression=True),
                         viewer=session.viewer, resume=not session.viewer and app.agent.can_continue, vision=app.args.vision,
                         media={str(i): len(m["images"]["hashes"]) for i, m in enumerate(session.messages, 1)
                                if m.get("images")})
        self.ui._changed()

    def state(self, revision, base=None):
        with self.ui._lock:
            if not self.busy and self.app.manager.sync():
                self.refresh()
            if revision == self.ui.revision:
                return {}
            # During inference only the current turn changes. Reconnects and
            # session switches always receive a complete transcript.
            if self.busy and self.base_events and self.base_revision in (revision, base):
                return dict(revision=self.ui.revision, busy=True, appendFrom=self.base_revision,
                            **self.ui.transcript(self.base_events))
            return dict(self.meta, revision=self.ui.revision, busy=self.busy, **self.ui.transcript())

    def start(self, data):
        text = data.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 256000:
            raise ValueError("请填写有效任务（最多 256000 字符）")
        text = text.strip()
        batch = attachments(data)
        command = text.split()[0] if text.startswith("/") else ""
        if command and (batch or command not in LOCAL | TASKS or text.split() in (["/resume"], ["/resume", "manage"])):
            raise ValueError("请使用侧栏恢复会话，或输入支持的命令。附件仅随新任务发送。")
        if command not in commands.VIEW_COMMANDS:
            self._check_write()
        if command not in LOCAL and not self.app.connected:
            raise ValueError("请先在终端 /settings 保存 API key，重启 Web 服务。")
        if batch:
            images.require_media(self.app.config, self.app.args.vision, batch)
        argument = text[len(command):].strip()
        if is_panel(command, argument):
            return self._panel_card(command, argument, data.get('usageTab', 0))
        self.base_revision = self.ui.revision
        self.base_events = len(self.ui.events) if command not in LOCAL else 0
        self.busy = True
        self.ui._changed()
        self.worker = threading.Thread(target=self.run, args=(text, batch))
        self.worker.start()
        return {}

    def _panel_card(self, command, argument, tab):
        panel = commands.info_panel(self.app, command, argument, tab=tab)
        card = {'statusCard': panel.text(), 'title': panel.title}
        if panel.tabs:
            card['tabs'] = [name for _, name in panel.tabs.pages]
            card['title'] = f'会话用量  {tab + 1}/{len(card["tabs"])}'
        return card

    def _check_write(self):
        if self.app.session.viewer:
            self.app.manager.prepare_write()
            self.app.manager.idle()

    def run(self, text, batch):
        try:
            if text.startswith("/"):
                commands.dispatch(self.app, text)
            else:
                if batch:
                    self.app.add_images(batch)
                self.app.run_task(text, interactive=False)
        except KeyboardInterrupt:
            self.ui.notice("任务已中断")
        except Exception as error:
            self.ui.error(str(error))
        finally:
            try:
                self.app.manager.idle()
                self.refresh()
            except Exception as error:
                self.ui.error(str(error))
            with self.ui._lock:
                self.busy = False
                self.ui._changed()

    def stop(self):
        if cancel := self.ui._cancel:
            cancel()

    def close(self):
        if self.worker:
            while self.worker.is_alive():
                self.stop()
                self.worker.join(.1)
        self.app.close()

    def request(self, route, data):
        if route == "/state":
            return self.state(data.get("revision"), data.get("base"))
        if route == "/stop":
            self.stop()
            return {}
        with self.ui._lock:
            if route == "/approve":
                self.ui.decide(data)
            elif self.busy or data.get("session") != self.app.session.data["id"]:
                raise ValueError("任务正在执行或会话已切换，请刷新")
            elif route == "/run":
                return self.start(data)
            elif route == "/management":
                return commands.management.overview(self.app)
            elif route == "/documents":
                return commands.management.browse(self.app, data)
            elif route == "/media":
                return self.media(data)
            else:
                raise ValueError("未知操作")
        return {}

    def media(self, data):
        files = images.archived(self.app.session, data.get("index"))
        n = data.get("file")
        if type(n) is not int or not 0 <= n < len(files):
            raise ValueError("附件编号无效")
        return dict(type=images.mime(files[n]), data=base64.b64encode(files[n]).decode("ascii"))


ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, value, mime="application/json"):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; object-src 'none'; "
                         "img-src 'self' blob:; media-src blob:; base-uri 'none'; form-action 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != self.server.host or self.path not in ASSETS:
            return self.send(404, {})
        name, mime = ASSETS[self.path]
        self.send(200, (Path(__file__).with_name("web_assets") / name).read_bytes(), mime)

    def do_POST(self):
        token = self.headers.get("Authorization", "")
        if (self.headers.get("Host") != self.server.host or self.headers.get("Origin") != "http://" + self.server.host
                or not secrets.compare_digest(token.encode(), self.server.auth)):
            return self.send(403, {})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 24 * 1024 * 1024:
                return self.send(413, {})
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                return self.send(400, {})
            result = self.server.workspace.request(self.path, data)
        except (ValueError, OSError, RecursionError) as error:
            return self.send(400, {"error": self.server.workspace.ui._safe(error)})
        self.send(200, result)


def serve(workspace, port):
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        token = secrets.token_urlsafe(32)
        server.host = f"127.0.0.1:{server.server_port}"
        server.auth = ("Bearer " + token).encode()
        server.workspace = workspace
        print(f"MiniAgent · 请在本机浏览器打开（链接仅限本人使用）\nhttp://{server.host}/#{token}", flush=True)
        server.serve_forever()


def main(arguments):
    options = parser(web=True)
    options.prog = "miniagent web"
    options.description = "MiniAgent · local browser, per-action approval by default"
    options.epilog = "Start with miniagent web -C PATH. Enter prompts and attachments in the browser."
    options.add_argument("--port", type=int, default=8765, help="Loopback port, 0 selects a free port")
    args = parse_options(arguments, options)
    if not 0 <= args.port <= 65535:
        options.error("无效端口")
    try:
        workspace = Workspace(args)
        try:
            serve(workspace, args.port)
        finally:
            workspace.close()
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError) as error:
        print(error)
        return 1
