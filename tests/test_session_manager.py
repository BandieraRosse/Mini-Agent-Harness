"""Exercise the controller and CLI against isolated storage."""
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import background, commands
from miniagent.lifecycle import Heartbeat, TerminalPolicy, log_event
from miniagent.session_title import _clean_title
from miniagent.sessions import Session, _short_title, read_checkpoint
from miniagent.tables import get_cwidth
from miniagent.storage import workspace_root
from tests.storage_case import StorageCase
from tests.test_sessions import tool_message


class SessionManagementTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.root = Path(os.environ["MINIAGENT_HOME"]) / "project"
        self.root.mkdir()
        self.owner = Session(self.root, "deepseek", "model")
        self.addCleanup(self.owner.close)
        self.identifier = self.owner.data["id"]
        self.log = workspace_root(self.root) / "logs/lifecycle.jsonl"

    def application(self, *args):
        with patch("miniagent.config.user_directory", return_value=self.root / "profile"):
            return self.terminal_app(self.root, *args)

    def test_clear_and_new_reload_project_instructions(self):
        path = self.root / "AGENTS.md"
        path.write_text("initial-rule", encoding="utf-8")
        app = self.application()
        self.assertIn("initial-rule", str(app.agent.fixed))
        path.write_text("updated-rule", encoding="utf-8")
        commands.dispatch(app, "/clear")
        self.assertIn("updated-rule", str(app.agent.fixed))
        self.assertNotIn("initial-rule", str(app.agent.fixed))
        path.unlink()
        commands.dispatch(app, "/new")
        self.assertNotIn("updated-rule", str(app.agent.fixed))

    def test_clear_keeps_session_on_instruction_error(self):
        app = self.application()
        session = app.session
        app.ui.draft = "unfinished"
        (self.root / "AGENTS.md").write_bytes(b"\xff")
        with patch.object(session, "close") as close, self.assertRaises(UnicodeDecodeError):
            commands.dispatch(app, "/clear")
        close.assert_not_called()
        self.assertIs(app.session, session)
        self.assertEqual(app.ui.draft, "unfinished")

    def test_status_prioritizes_settings_and_summary_only_shows_usage(self):
        app = self.application()
        with patch.object(app.ui, "editor", Mock()):
            rows = dict(commands.status_rows(app))
            self.assertEqual(list(rows), ['模型', '权限', '目录', '', '会话', '能力'])
            self.assertNotIn('Grammar', rows['能力'])
            self.assertEqual(rows["目录"], str(self.root))
            self.assertIn(app.session.data["id"], rows["会话"])
            with self.assertRaisesRegex(ValueError, '不接受参数'):
                commands.dispatch(app, '/usage summary')
            summary = commands.info_panel(app, "/usage", "").text()
            self.assertIn('本会话累计: 0 tokens', summary)
            self.assertIn('上下文:', summary)
            self.assertNotIn('Grammar 路由', summary)
            timing = commands.info_panel(app, '/usage', '', tab=4)
            self.assertIn('会话性能', timing.text())
            self.assertIn('延迟未知', timing.text())
            with self.assertRaisesRegex(ValueError, '无效用量标签'):
                commands.info_panel(app, '/usage', '', tab=5)
        self.assertTrue({"模型", "权限", "估算", "用量"} <= dict(commands.status_rows(app)).keys())

    def test_running_commands_distinguish_panels_menus_and_idle_only_operations(self):
        app = self.application()
        with patch.object(app.ui, "_busy", True):
            self.assertIn("status", commands.menu_names(app))
            self.assertNotIn("new", commands.menu_names(app))
            for command in ("/status", "/usage", "/logs", "/help", "/skills"):
                panel = app.ui.running_command(command)
                self.assertEqual((panel() if callable(panel) else panel)["kind"], "panel")
            for command in ("/jobs", "/permissions", "/settings", "/model"):
                self.assertEqual(app.ui.running_command(command)["kind"], "choose")
            app.ui.running_command('/permissions trust')
            self.assertEqual(app.ui.approval, 'trust')
            for command in ("/new", "/permissions invalid", "/skills install test", "/cancel"):
                with self.assertRaises(ValueError):
                    app.ui.running_command(command)
            app.ui.running_command('/permissions read-only')
            with self.assertRaises(ValueError):
                app.ui.running_command("/shell")

    def test_context_menu_and_job_confirmation(self):
        app = self.application()
        self.assertNotIn("jobs", commands.menu_names(app))
        with patch.object(app, "agent", can_continue=True), patch.object(app, "processes", has_jobs=True) as processes:
            self.assertTrue({"continue", "jobs"} <= commands.menu_names(app))
            processes.list_jobs.return_value = [dict(job_id="abc", complete=False, elapsed=3, command="test")]
            with patch.object(app.ui, "choose", side_effect=["abc", "no", "abc", "yes"]), \
                    patch.object(commands, "work") as work:
                commands.manage_jobs(app)
                work.assert_not_called()
                commands.manage_jobs(app)
                work.assert_called_once_with(app, "/cancel", "abc")

    def test_thinking_changes_only_current_model_effort(self):
        app = self.application()
        app.change_model('deepseek-v4-pro high')
        with patch.object(app.ui, 'choose', return_value='low') as picker:
            commands.dispatch(app, '/thinking')
            self.assertEqual(picker.call_args.kwargs['default'], 'high')
        self.assertEqual((app.config.model, app.config.reasoning_effort), ('deepseek-v4-pro', 'low'))
        with self.assertRaises(ValueError):
            commands.dispatch(app, '/thinking off')
        self.assertEqual(app.config.thinking_display, 'auto')

    def test_settings_and_resume_management_routes(self):
        app = self.application()
        with patch.object(app.ui, "choose", return_value="manage"), patch.object(app.manager, "menu") as manage:
            commands.dispatch(app, "/resume")
            manage.assert_called_once_with()
        for action, value in (("api", "chat"), ("thinking", "off")):
            with patch.object(app.ui, "choose", side_effect=[action, value]), patch.object(commands, "mode_command") as mode:
                commands.dispatch(app, "/settings")
                mode.assert_called_once_with(app, "/" + action, value)

    def test_title_request_uses_redacted_excerpt_only_and_is_not_replayed(self):
        app = self.application()
        app.session.on_message = app.manager.update_title
        app.redact.add("test-secret")
        first = "修复 test-secret " + "x" * 2100
        with patch("miniagent.session_title.ChatClient") as client:
            client.return_value.complete.return_value = {
                "choices": [{"message": {"content": "修复登录错误"}, "finish_reason": "stop"}]}
            app.session.append(dict(role="user", content=first))
            request = app.manager.title_request
            request.thread.join(2)
            self.assertTrue(app.session.data["title"].endswith("…"))
            app.manager.sync()
            app.manager.prepare_write()
            app.session.append(dict(role="user", content="另外一条消息"))
            app.load(app.session.data["id"])
            self.assertEqual(app.session.data["title"], "修复登录错误")
            self.assertEqual(len(app.session.messages), 2)
            client.return_value.complete.assert_called_once()
            args, kwargs = client.return_value.complete.call_args
            self.assertIsNone(kwargs["tools"])
            self.assertEqual(len(args[0]), 2)
            self.assertEqual(args[0][-1]["content"], app.redact(first)[:2000])

    def test_disabled_auto_title_keeps_local_name_without_call(self):
        app = self.application("--no-auto-title")
        app.session.on_message = app.manager.update_title
        with patch("miniagent.session_title.ChatClient") as client:
            app.session.append(dict(role="user", content="first\n task"))
            app.session.append(dict(role="user", content="later"))
            client.assert_not_called()
        self.assertEqual(read_checkpoint(app.session.path)["title"], "first task")

    def test_title_failure_manual_rename_and_switch_are_safe(self):
        app = self.application()
        app.session.on_message = app.manager.update_title
        with patch("miniagent.session_title.ChatClient") as client:
            client.return_value.complete.side_effect = TimeoutError()
            app.session.append(dict(role="user", content="first task"))
            request = app.manager.title_request
            request.thread.join(2)
            app.manager.sync()
            self.assertEqual(app.session.data["title"], "first task")
            request.result = "late answer"
            commands.dispatch(app, "/rename first task")
            self.assertFalse(request.apply(app.session))
            self.assertEqual(app.session.data["title_source"], "manual")
            app.new_session()
            self.assertFalse(request.apply(app.session))
            self.assertNotIn("title", app.session.data)

    def test_concise_title_cleaning_and_truncation(self):
        self.assertEqual(_clean_title('"优化会话命名机制。"'), "优化会话命名机制")
        self.assertEqual(_clean_title("`Fix login error.`"), "Fix login error")
        self.assertIsNone(_clean_title("这是一个过长的解释性回复" * 6))
        clipped = _clean_title("Fix authentication session timeout issue")
        self.assertTrue(clipped.endswith("…"))
        self.assertLessEqual(get_cwidth(clipped), 24)
        self.assertNotIn("timeo", clipped)
        local = _short_title("请帮我完整排查一下 miniagent 里的并发编辑提醒和会话命名")
        self.assertTrue(local.endswith("…"))
        self.assertLessEqual(get_cwidth(local), 24)

    def test_brief_rows_use_existing_header_journal_and_no_extra_writes(self):
        self.owner.append(dict(role='user', content='old'))
        self.owner.append(dict(role='assistant', content='body ' * 4000))
        self.owner.save()
        listing = Session(self.root, 'custom', 'fake')
        self.addCleanup(listing.close)
        before = {p: p.stat().st_mtime_ns for p in self.owner.directory.parent.rglob('*')}
        with patch('miniagent.session_catalog.read_checkpoint', side_effect=AssertionError('full parse')):
            listing.catalog.prewarm(listing)
            listing.catalog.worker.join(timeout=5)
            self.assertFalse(listing.catalog.worker.is_alive())
            self.assertIn(self.owner.path, listing.catalog.rows)
            row, = listing.list_saved(brief=True)
            self.assertNotIn('search', row)
            self.assertNotIn('tokens', row)
            self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.owner.directory.parent.rglob('*')})
            with patch('miniagent.sessions.now', return_value='2027-01-02T03:00:00Z'):
                self.owner.append(dict(role='assistant', content='journal'))
            self.assertEqual(listing.list_saved(brief=True)[0]['updated_at'], '2027-01-02T03:00:00Z')
            self.owner.data.update(title='new')
            self.owner.save()
            self.assertEqual(listing.list_saved(brief=True)[0]['title'], 'new')
            self.owner.data.update(archived=True)
            self.owner.save()
            self.assertFalse(listing.list_saved(brief=True))
        self.assertEqual(listing.list_saved(all_sessions=True)[0]['count'], 3)

    def test_legacy_listing_cached_in_memory_without_rewriting(self):
        self.owner.append(dict(role='user', content='old'))
        path = self.owner.path
        original = json.dumps(self.owner.data).encode()
        path.write_bytes(original)
        with patch('miniagent.session_catalog.read_checkpoint', wraps=read_checkpoint) as read:
            self.assertEqual(self.owner.list_saved(brief=True)[0]['title'], 'old')
            self.assertEqual(self.owner._resolve_id('latest'), self.identifier)
            read.assert_called_once_with(path)
        self.assertEqual(path.read_bytes(), original)

    def test_resume_orders_by_message_instant_and_shows_names(self):
        with patch("miniagent.sessions.now", return_value="2024-01-02T01:00:00+08:00"):
            self.owner.append(dict(role="user", content="较早任务"))
        other = Session(self.root, "deepseek", "model")
        self.addCleanup(other.close)
        with patch("miniagent.sessions.now", return_value="2024-01-01T18:00:00Z"):
            other.append(dict(role="user", content="最近任务"))
        self.assertEqual(self.owner._resolve_id("latest"), other.data["id"])
        app = self.application()
        with patch.object(app.ui, "choose", return_value=None) as choose:
            commands.dispatch(app, "/resume")
        first, second = choose.call_args.args[1][:2]
        self.assertEqual(first[0], other.data["id"])
        self.assertIn("最近任务", first[1])
        self.assertIn("较早任务", second[1])

    def test_session_picker_searches_body_and_follows_busy_owner(self):
        self.owner.append(dict(role="user", content="title"))
        self.owner.append(dict(role="assistant", content="Body keyword"))
        app = self.application()
        with patch.object(app.ui, "choose", return_value=self.identifier) as choose:
            commands.dispatch(app, "/session KEYWORD")
        options = choose.call_args.args[1]
        self.assertEqual(options[0][0], self.identifier)
        self.assertNotIn(self.identifier, options[0][1])
        self.assertNotIn("keyword", options[0][1])
        self.assertTrue(app.session.viewer)
        for command in ("/sessions", "/resume"):
            with patch.object(app.ui, "choose", return_value=None) as choose:
                commands.dispatch(app, command)
                choose.assert_called_once()

    def test_only_real_messages_create_files(self):
        for _ in range(100):
            session = Session(self.root, "deepseek", "model")
            session.save()
            session.close()
        app = self.application()
        for command in ("/status", "/save", "/new", "/clear", "/quit"):
            commands.dispatch(app, command)
        self.assertFalse(self.owner.directory.exists())
        self.assertFalse(self.log.exists())

    def test_view_two_clients_without_repair_then_transfer(self):
        self.owner.data["status"] = "running"
        self.owner.append(dict(role="user", content="work"))
        self.owner.append(tool_message("call"))
        original = self.owner.path.read_bytes()
        primary = self.application("--resume", self.identifier[-8:])
        other = self.application("--view", "latest")
        for client in (primary, other):
            self.assertTrue(client.session.viewer)
            self.assertNotIn("permissions", commands.menu_names(client))
            self.assertEqual(client.session.data["status"], "running")
            self.assertEqual(len(client.session.messages), 2)
            with self.assertRaisesRegex(ValueError, "只读"):
                commands.dispatch(client, "/compact")
            with self.assertRaisesRegex(ValueError, "已在使用"):
                commands.dispatch(client, "/takeover")
        self.assertEqual(original, self.owner.path.read_bytes())
        self.owner.append(dict(role="tool", tool_call_id="call", content='{"ok":true}'))
        for client in (primary, other):
            client.manager.next_poll = 0
            client.manager.sync()
            self.assertEqual(client.session.messages[-1]["content"], '{"ok":true}')
        self.owner.close()
        commands.dispatch(primary, "/takeover")
        self.assertFalse(primary.session.viewer)
        commands.dispatch(primary, "/detach")
        commands.dispatch(other, "/takeover")
        self.assertFalse(other.session.viewer)
        self.assertTrue(primary.session.viewer)

    def test_incremental_refresh_handles_partial_journal_and_rotation(self):
        self.owner.append(dict(role="user", content="work"))
        primary = self.application("--view", self.identifier)
        manager = primary.manager
        manager.sync()
        self.owner.append(dict(role="assistant", content="reply"))
        journal = self.owner.path.with_suffix(".jsonl")
        line = journal.read_bytes()
        journal.write_bytes(line[:-1])
        with patch("miniagent.sessions.read_checkpoint", side_effect=AssertionError("unexpected full read")):
            manager.next_poll = 0
            self.assertFalse(manager.sync())
            journal.write_bytes(line)
            manager.next_poll = 0
            self.assertTrue(manager.sync())
        self.assertEqual(primary.session.messages[-1]["content"], "reply")
        self.owner.save()
        self.owner.append(dict(role="user", content="new"))
        manager.next_poll = 0
        self.assertTrue(manager.sync())
        self.assertEqual(primary.session.messages, self.owner.messages)

    def test_idle_windows_alternate_writes_without_detach_or_stale_saves(self):
        self.owner.append(dict(role="user", content="original"))
        self.owner.close()
        first, second = [self.application("--resume", self.identifier) for _ in range(2)]
        self.assertFalse(first.session.viewer)
        self.assertFalse(second.session.viewer)
        first.manager.prepare_write()
        first.session.append(dict(role="assistant", content="new reply"))
        with self.assertRaisesRegex(ValueError, "只读"):
            commands.dispatch(second, "/rename stale")
        first.manager.idle()
        commands.dispatch(second, "/rename updated")
        second.manager.idle()
        first.manager.prepare_write()
        self.assertEqual(first.session.data["title"], "updated")
        self.assertEqual(first.session.messages[-1]["content"], "new reply")
        self.assertEqual(len(first.session.messages), 2)

    def test_busy_resume_becomes_writable_but_explicit_view_does_not(self):
        self.owner.append(dict(role="user", content="task"))
        resumed = self.application("--resume", self.identifier)
        explicit = self.application("--view", self.identifier)
        self.owner.append(dict(role="assistant", content="done"))
        self.owner.close()
        resumed.manager.sync()
        explicit.manager.sync()
        self.assertFalse(resumed.session.viewer)
        self.assertTrue(explicit.session.viewer)
        self.assertEqual(resumed.session.messages[-1]["content"], "done")
        with self.assertRaisesRegex(ValueError, "只读"):
            commands.dispatch(explicit, "/rename wrong")

    def test_takeover_stops_detached_action_before_recovering(self):
        self.owner.data["status"] = "running"
        self.owner.append(dict(role="user", content="task"))
        self.owner.append(tool_message("pending"))
        client = self.application("--resume", self.identifier)
        ui = self.application().ui
        ui.detached = True
        ready = threading.Event()

        def action():
            background.watch_handoff(self.owner, ui)
            ready.set()
            ui._cancel_event.wait(8)
            ui.check_cancelled()

        def worker():
            try:
                ui.interactive_action(action, None, None, False, lambda: None)
            except KeyboardInterrupt:
                self.owner.data["status"] = "interrupted"
                self.owner.save()
            finally:
                self.owner.close()

        thread = threading.Thread(target=worker)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.assertTrue(ready.wait(2))
        commands.dispatch(client, "/takeover")
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(client.session.viewer)
        self.assertTrue(client.agent.can_continue)
        result = client.session.messages[-1]
        self.assertEqual(result["tool_call_id"], "pending")
        self.assertTrue(json.loads(result["content"])["interrupted"])

    def test_background_disconnect_rejects_pending_approval_and_preserves_permissions(self):
        app = self.application()
        policy = TerminalPolicy(app, 30, 15, "background")
        ui = app.ui
        ui._busy, ui._accept_followups = True, True
        ui._approval = {"allowed": False}
        self.assertFalse(policy.disconnected(ui))
        ui._approval = None
        self.assertTrue(policy.disconnected(ui))
        self.assertTrue(ui.detached)
        self.assertFalse(ui.request_approval("needs approval"))

    def test_markdown_menu_refreshes_cached_replies_and_persists(self):
        app = self.application()
        ui = app.ui
        body = '> 说明\n---\n- [x] 完成\n' + r'\(\pi\)'
        original = '> 说明\n---\n• [x] 完成\nπ'
        decorated = '│ 说明\n───\n☑ 完成\nπ'
        with patch.object(ui, 'editor', Mock()):
            ui.restore([{'role': 'assistant', 'content': body}])
            def shown():
                return ''.join(text for _, text in ui.fragments())
            self.assertIn(original, shown())
            with patch.object(ui, 'choose', side_effect=['terminal', 'markdown_mode', 'detailed']) as menu:
                commands.settings(app, '/settings', '')
                self.assertEqual(menu.call_args.kwargs['default'], 'basic')
            self.assertIn(decorated, shown())
            self.assertNotIn(original, shown())
            app.preferences.save(app.config)
            self.assertEqual(self.application().ui.markdown_mode, 'detailed')
            with patch.object(ui, 'choose', side_effect=['terminal', 'markdown_mode', 'basic']) as menu:
                commands.settings(app, '/settings', '')
                self.assertEqual(menu.call_args.kwargs['default'], 'detailed')
            self.assertIn(original, shown())
            self.assertNotIn(decorated, shown())
        self.assertEqual(self.application().ui.markdown_mode, 'basic')

    def test_running_markdown_menu_defers_until_safe_point(self):
        from miniagent.live_action import ActionEvent
        ui = self.application().ui
        action = ActionEvent()
        with patch.object(ui, '_cancel_event', action):
            settings = ui.running_command('/settings')
            menu = settings['select']('markdown_mode')
            self.assertEqual(menu['options'][menu['index']][0], 'basic')
            menu['select']('detailed')
            self.assertEqual(ui.markdown_mode, 'basic')
            action.drain(ui)
            self.assertEqual(ui.markdown_mode, 'detailed')

    def test_terminal_preferences_survive_model_changes(self):
        from miniagent.config import Preferences
        with patch("miniagent.config.user_directory", return_value=self.root / "profile"):
            prefs = Preferences()
            prefs.save_terminal("heartbeat", 0)
            prefs.save_terminal("idle_timeout", 45)
            prefs.save(prefs.config())
            self.assertEqual(Preferences().data["terminal"], {"heartbeat": 0, "idle_timeout": 45})

    def test_view_and_resume_do_not_reorder_sessions(self):
        self.owner.append(dict(role="user", content="original task"))
        self.owner.close()
        original = self.owner.path.read_bytes()
        primary = self.application("--resume", self.identifier)
        commands.dispatch(primary, "/quit")
        primary.close()
        self.assertEqual(original, self.owner.path.read_bytes())

    def test_management_metadata_delete_and_busy_lock(self):
        self.owner.append(dict(role="user", content="test\ntask"))
        app = self.application()
        manager = app.manager
        self.assertEqual(app.session.list_saved()[0]["title"], "test task")
        with self.assertRaisesRegex(ValueError, "已在使用"):
            manager.delete(self.identifier)
        self.owner.close()
        manager.change(self.identifier, title="new name", archived=True)
        self.assertFalse(app.session.list_saved())
        row = app.session.list_saved(all_sessions=True)[0]
        self.assertEqual(row["title"], "new name")
        self.assertTrue(manager.choices([row], "NEW"))
        with patch.object(app.ui, "choose", side_effect=["delete", "no"]):
            manager.actions(row)
        self.assertTrue(self.owner.path.exists())
        with patch.object(app.ui, "choose", side_effect=["delete", "yes"]):
            manager.actions(row)
        self.assertFalse(self.owner.path.exists())

    def test_idle_exit_failure_and_draft_restore(self):
        app = self.application()
        app.policy = TerminalPolicy(app, 30, 0, "save")
        app.session.append(dict(role="user", content="sensitive task text"))
        app.redact.add("secret-key")
        with patch.object(app.session, "save", side_effect=OSError()):
            self.assertFalse(app.idle_exit("secret-key"))
        self.assertTrue(app.idle_exit("next secret-key"))
        app.close()
        data = read_checkpoint(app.session.path)
        self.assertEqual(data["draft"], "next [REDACTED]")
        self.assertEqual(data["exit_reason"], "idle_exit")
        self.assertNotIn("sensitive task", self.log.read_text())
        self.assertNotIn("secret-key", self.log.read_text())
        events = [json.loads(line)["event"] for line in self.log.read_text().splitlines()]
        self.assertEqual(events, ["session_created", "save_failed", "idle_exit"])
        self.assertEqual(self.application("--resume", "latest").ui.draft, "next [REDACTED]")

    def test_logs_rotate_and_no_save_is_silent(self):
        self.log.parent.mkdir(parents=True)
        self.log.write_bytes(b"x" * (5 * 1024 * 1024))
        log_event(self.owner, "idle_exit")
        self.assertTrue(self.log.with_suffix(".jsonl.1").exists())
        self.owner.enabled = False
        log_event(self.owner, "normal_exit")
        self.assertEqual(json.loads(self.log.read_text())["event"], "idle_exit")

    def test_only_ssh_probes_and_timeout_is_not_confirmation(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(TerminalPolicy(None, 30, 15, "save").heartbeat.interval)
        output = Mock(responds_to_cpr=True)
        beat = Heartbeat(15)
        due = beat.next
        beat.tick(output, due)
        output.ask_for_cpr.assert_called_once()
        self.assertIsNone(beat.confirmed)
        beat.acknowledge(due + 1)
        self.assertTrue(beat.confirmed)
        beat.tick(output, due + 15)
        beat.tick(output, due + 30)
        self.assertFalse(beat.confirmed)
        output.responds_to_cpr = False
        beat.tick(output, due + 45)
        self.assertFalse(beat.pending)
        self.assertEqual(output.ask_for_cpr.call_count, 3)

    @patch.object(TerminalPolicy, "connected", lambda *_: False)
    def test_idle_timing_ignores_running_work_and_resets_on_input(self):
        app = self.application()
        policy = TerminalPolicy(app, 30, 0, "save")
        ui = app.ui
        ui._busy = True
        self.assertFalse(policy.countdown(ui, 3000))
        ui._busy = False
        ui._request = {"kind": "read"}
        self.assertFalse(policy.countdown(ui, 4000))
        with patch.object(app.processes, "list_jobs", return_value=[dict(complete=False, purpose="task")]):
            self.assertFalse(policy.countdown(ui, 6500))
        self.assertFalse(policy.countdown(ui, 8299))
        self.assertIn("00:01", policy.warning)
        with patch("miniagent.lifecycle.monotonic", return_value=8299):
            policy.touch()
        self.assertFalse(policy.countdown(ui, 8300))
        self.assertTrue(policy.countdown(ui, 10099))
        ui._request = None

    @patch.object(TerminalPolicy, "connected", lambda *_: False)
    def test_approval_timeout_cancels_without_approving(self):
        app = self.application()
        policy = TerminalPolicy(app, 30, 0, "save")
        ui = app.ui
        ui._busy, ui._approval, ui._cancel = True, {"allowed": False}, Mock()
        with patch("miniagent.lifecycle.monotonic", side_effect=[0, 1800]):
            for _ in range(2):
                policy.tick(ui, Mock(), SimpleNamespace(text=""), Mock())
        ui._cancel.assert_called_once()
        self.assertFalse(ui._approval["allowed"])
        ui._approval = ui._cancel = None
