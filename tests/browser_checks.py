"""Opt-in local browser checks: make test-browser."""
import json
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from miniagent import commands, storage
from miniagent.cli import parse_options
from miniagent.sessions import Session
from miniagent.web import BrowserUI, Workspace
from tests.storage_case import StorageCase


class BrowserChecks(StorageCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def session(self, path):
        path.mkdir(parents=True, exist_ok=True)
        session = Session(path, "openai", "test")
        self.addCleanup(session.close)
        return session

    def test_browser_resume_changes_model_and_drops_previous_provider_key(self):
        saved = self.session(self.root)
        saved.append(dict(role="user", content="work"))
        saved.close()
        with patch("miniagent.cli.load_saved_api_key", side_effect=["first-key", None]) as keys:
            web = Workspace(parse_options(["-C", str(self.root), "--provider", "deepseek", "--no-save"]))
            self.addCleanup(web.close)
            web.app.load(saved.data["id"])
        self.assertEqual(keys.call_args.args[0].provider, "openai")
        self.assertFalse(keys.call_args.kwargs["import_legacy"])
        self.assertFalse(web.app.connected)
        self.assertIsNone(web.app.key)
        self.assertEqual(web.app.agent.client.config.model, "test")

    def test_browser_local_controls_without_credentials(self):
        with patch("miniagent.cli.load_saved_api_key", return_value=None):
            web = Workspace(parse_options(["-C", str(self.root), "--no-save"]))
        self.addCleanup(web.close)
        state = web.state(None)
        self.assertEqual(state["permission"], "ask")
        self.assertIn(state["search"], ("auto", "native", "bing", "exa", None))
        self.assertEqual(web.state(state["revision"]), {})
        for text in ["/permissions trust", "/provider", "/settings", "/resume", "/resume manage", "send"]:
            with self.assertRaises(ValueError):
                web.request("/run", dict(session=state["session"], text=text))
        with self.assertRaises(ValueError):
            web.request("/run", dict(session="other", text="/new"))
        card = web.request("/run", dict(session=state["session"], text="/status"))["statusCard"]
        self.assertFalse(web.busy)
        self.assertIn(str(self.root), card)
        self.assertNotIn("其中压缩请求", card)
        self.assertIn("模型:", card)
        self.assertIn("权限:", card)
        self.assertNotIn("上下文 ≈", card)
        self.assertEqual(set(state["shortcuts"]), {"/status", "/usage", "/compact", "/skills"})
        self.assertEqual(web.state(None)["events"], state["events"])
        query = dict(session=state['session'], text='/usage')
        tabs = web.request('/run', query)['tabs']
        window = web.request('/run', dict(query, usageTab=tabs.index('窗口')))
        self.assertIn('#1 当前', window['statusCard'])
        self.assertEqual(tabs, ['概览', '工具', '逐轮', '窗口', '性能'])
        timing = web.request('/run', dict(query, usageTab=tabs.index('性能')))
        self.assertIn('无请求计时记录', timing['statusCard'])
        with self.assertRaisesRegex(ValueError, '无效用量标签'):
            web.request('/run', dict(query, usageTab=len(tabs)))
        self.assertEqual(web.state(None)["events"], state["events"])
        self.assertFalse(storage.workspace_root(self.root).exists())

    def test_browser_profile_effort_and_tools_after_resume(self):
        with (patch("miniagent.config.user_directory", return_value=self.root / "config"),
              patch("miniagent.cli.load_saved_api_key", return_value=None)):
            web = Workspace(parse_options(["-C", str(self.root), "--trust", "--search"]))
        self.addCleanup(web.close)

        def run(text):
            web.request("/run", dict(session=web.meta["session"], text=text))
            web.worker.join(5)
            self.assertFalse(web.busy)
            return web.state(None)

        web.app.change_model("target low")
        web.app.change_model("previous high")
        run("/agent create review description prompt target read_file")
        state = run("/agent use review")
        self.assertEqual((state["agent"], state["model"], state["effort"]), ("review", "target", "low"))
        self.assertFalse(web.app.session.path.exists())
        web.app.session.append(dict(role="user", content="review this"))
        run("/api responses")
        run("/search native")
        self.assertIsNone(run("/new")["agent"])
        web.app.change_model("previous")
        restored = run("/resume " + state["session"])
        self.assertEqual((restored["agent"], restored["effort"], restored["search"]), ("review", "low", "native"))
        self.assertEqual(web.app.agent.client.config.api_mode, "responses")
        self.assertEqual(web.app.agent.fixed[-1]["content"], "prompt")
        tools = web.app.agent.tools
        self.assertEqual([item["function"]["name"] for item in tools.schemas], ["read_file"])
        self.assertEqual(tools.execute("web_search", {"query": "test"})["error_code"], "PERMISSION_DENIED")

    def test_browser_uses_saved_markdown_mode_without_changing_source(self):
        from miniagent.config import Preferences
        from miniagent.transcript import TextRecord
        Preferences().save_terminal('markdown_mode', 'detailed')
        with patch('miniagent.cli.load_saved_api_key', return_value=None):
            web = Workspace(parse_options(['-C', str(self.root), '--no-save']))
        self.addCleanup(web.close)
        row = web.ui.record(TextRecord('- [x] done', markdown=True))
        self.assertEqual(row['text'], '- [x] done')
        self.assertEqual(''.join(t for _, t in row['fragments']), '☑ done')
        source = r'\[\begin{aligned}x&=2^2\\&=4\end{aligned}\]'
        row = web.ui.record(TextRecord(source, markdown=True))
        self.assertEqual(row['text'], source)
        self.assertEqual(row['fragments'], [('class:md.math', 'x = 2²\n  = 4')])

    def test_browser_keeps_final_output_of_merged_terminal_wait(self):
        ui = BrowserUI("ask")
        ui.tool("run_command", {"command": "make test"})
        ui.result({"job_id": "j", "ok": True, "complete": False})
        ui.tool("poll_command", {"job_id": "j"})
        ui.result({"job_id": "j", "ok": True, "complete": True, "exit_code": 0, "output": "passed"})
        self.assertIn("passed", ui.transcript()["events"][-1]["text"])

    def test_approval_bound_to_one_request(self):
        ui = BrowserUI("ask")
        ready = threading.Event()
        ui.redact.add("secret")
        answers = []
        with patch.object(ui, "_changed", side_effect=ready.set):
            worker = threading.Thread(target=lambda: answers.append(ui.approve("shell", "test secret")), daemon=True)
            worker.start()
            self.assertTrue(ready.wait(2))
            with self.assertRaises(ValueError):
                ui.decide({"allow": True})
            approval = ui.transcript()["approval"]
            self.assertNotIn("secret", approval["details"])
            ui.decide(dict(id=approval["id"], allow=False))
            worker.join(2)
            self.assertEqual(answers, [False])
            with self.assertRaises(ValueError):
                ui.decide(dict(id=approval["id"], allow=True))

    def test_web_and_dispatch(self):
        (self.root / "a b.md").write_text("asyncio document", encoding="utf-8")
        with patch("miniagent.cli.load_saved_api_key", return_value=None):
            default_web = Workspace(parse_options(["-C", str(self.root), "--no-save", "--trust", "--search"]))
            self.addCleanup(default_web.close)
            default_session = default_web.app.session.data["id"]
            default_info = default_web.request("/management", dict(session=default_session))
            self.assertFalse(default_info["rag_enabled"])
            with self.assertRaisesRegex(ValueError, "--enable-rag"):
                default_web.request("/documents", dict(session=default_session, corpus="demo"))
            web = Workspace(parse_options(["-C", str(self.root), "--no-save", "--trust", "--search", "--enable-rag"]))
        self.addCleanup(web.close)
        session = web.app.session.data["id"]
        web.request("/run", dict(session=session, text='/corpus ["create","demo"]'))
        web.worker.join(4)
        info = web.request("/management", dict(session=session))
        self.assertEqual(info["corpora"][0]["name"], "demo")
        commands.dispatch(web.app, '/corpus add demo "a b.md"')
        commands.dispatch(web.app, "/corpus search demo asyncio")
        self.assertIn("asyncio", json.dumps(web.ui.transcript()))
        page = web.request("/documents", dict(session=session, corpus="demo"))
        self.assertEqual(page["rows"][0]["path"], "a b.md")
        page = web.request("/documents", dict(session=session, corpus="demo", doc=1))
        self.assertIn("asyncio", page["rows"][0]["text"])

    def test_restored_card_precedes_reply(self):
        browser = BrowserUI("ask")
        self.addCleanup(browser.close)
        browser.restore([{"role": "assistant", "content": "answer",
                          "search_lead": "lead",
                          "search_notes": ["模型调用了厂商自带搜索 · harness"]}])
        kinds = [row["kind"] for row in browser.transcript()["events"]]
        self.assertLess(kinds.index("tool"), max(i for i, k in enumerate(kinds) if k != "tool"))
        self.assertGreater(kinds.index("tool"), 0)


    def test_restored_thought(self):
        msg = {"role": "assistant", "content": "answer", "reasoning_content": "step"}
        ui = BrowserUI("ask")
        self.addCleanup(ui.close)
        ui.restore([msg])
        self.assertIn("step", ui.transcript()["events"][0]["text"])

    def test_restored_search(self):
        notes = ["模型调用了厂商自带搜索 · python", "来源 · Python https://python.org"]
        browser = BrowserUI("ask")
        self.addCleanup(browser.close)
        browser.restore([{"role": "assistant", "content": "ok", "search_notes": notes}])
        tool_rows = [row for row in browser.transcript()["events"] if row["kind"] == "tool"]
        self.assertEqual(len(tool_rows), 1)
        self.assertIn("Web search · 厂商", tool_rows[0]["text"])

    def test_compaction_panels(self):
        from tests.compaction_case import CompactionCase

        case = CompactionCase()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.raw.append(dict(role="user", content="request"))
        case.command("compiler output")
        case.reply("summary", keep=[dict(id=3, ranges=[[0, 2]])])
        case.agent.compact(True)
        case.session.append(dict(role="user", content="next task"))
        restored = case.session
        browser = BrowserUI("trust")
        browser.restore(restored.messages, restored.data)
        event = browser.transcript()["events"][-2]
        self.assertEqual(event["kind"], "compact")
        self.assertEqual([p["key"] for p in event["panels"]], ["choices", "memory", "budget", "index"])
        self.assertIn("行号范围无效", event["panels"][0]["body"])

    def test_viewer_shortcuts_and_write_guard(self):
        saved = self.session(self.root)
        saved.append(dict(role="user", content="work"))
        with patch("miniagent.cli.load_saved_api_key", return_value=None):
            web = Workspace(parse_options(["-C", str(self.root), "--view", "latest"]))
        self.addCleanup(web.close)
        state = web.state(None)
        self.assertTrue(state["viewer"])
        self.assertEqual(set(state["shortcuts"]), {"/status", "/usage", "/takeover"})
        with self.assertRaisesRegex(ValueError, "只读"):
            web.start({"text": "write"})
