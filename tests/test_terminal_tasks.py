"""Exercise keyboard input against the actual prompt_toolkit applications."""
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from miniagent.security import Redactor
from miniagent.ui import Terminal
from tests.terminal_case import LiveTerminalCase


class TerminalTaskTests(LiveTerminalCase):
    def test_shift_left_withdraws_only_newest_and_preserves_draft(self):
        with self.terminal() as env:
            ready, resubmit, submitted = [threading.Event() for _ in range(3)]
            def rendered(app, text):
                if app.current_buffer.text == 'B' and env.ui._pending_inputs == ['A']:
                    ready.set()
                if env.ui._pending_inputs == ['B']:
                    submitted.set()
            self.observe(env.ui, rendered)
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('A\rB\r\x1b[1;2D')
                self.wait(resubmit)
                env.pipe.send_text('\r')
            def work():
                env.ui.tool('poll_command', {'job_id': 'j'})
                self.wait(ready)
                buf = env.ui._input_buffer
                self.assertEqual(buf.cursor_position, 1)
                self.assertFalse(env.ui.withdraw_pending_input(buf))
                self.assertEqual(env.ui.take_pending_inputs(), ['A'])
                resubmit.set()
                self.wait(submitted)
                self.assertEqual(env.ui.take_pending_inputs(), ['B'])
                self.assertFalse(env.ui.withdraw_pending_input(buf))
                env.ui.result({'ok': True})
            env.send(keys)
            env.ui.run_action(work, allow_input=True)

    def test_withdraw_and_take_are_exclusive(self):
        from prompt_toolkit.buffer import Buffer
        ui = Terminal(Redactor(), plain=True)
        ui._busy = ui._accept_followups = True
        for _ in range(20):
            ui._pending_inputs = ['A', 'B']
            buf = Buffer()
            taken = []
            gate = threading.Barrier(2)
            def take():
                gate.wait()
                taken.extend(ui.take_pending_inputs())
            worker = threading.Thread(target=take)
            worker.start()
            gate.wait()
            ui.withdraw_pending_input(buf)
            worker.join()
            self.assertEqual(taken + ([buf.text] if buf.text else []), ['A', 'B'])

    def test_status_scrolls_and_closes_without_transcript(self):
        from miniagent.panels import Panel
        with self.terminal() as env:
            env.ui.color = True
            colors = set()
            visible, scrolled = threading.Event(), threading.Event()
            def rendered(app, text):
                info = app.menu_window.render_info
                if info and env.ui._request:
                    if '目录' in ''.join(t for _, t in info.ui_content.get_line(0)):
                        screen = app.renderer.last_rendered_screen
                        pos = screen.visible_windows_to_write_positions[app.menu_window]
                        for y in (pos.ypos - 2, pos.ypos - 1, pos.ypos, pos.ypos + pos.height):
                            for x in range(pos.width - 1):
                                style = screen.data_buffer[y][x].style
                                colors.add(app.style.get_attrs_for_style_str(style).bgcolor)
                        visible.set()
                    if env.ui._request.get('index', 0):
                        scrolled.set()
            self.observe(env.ui, rendered)
            def keys():
                self.wait(visible)
                env.pipe.send_text('\x1b[6~')
                self.wait(scrolled)
                env.pipe.send_text('\x1b')
            before = list(env.ui.events)
            env.send(keys)
            panel = Panel('状态', env.ui._safe)
            panel.status([('目录', '中文目录/' * 100)] * 5)
            env.ui.show_panel(panel)
            self.assertEqual(colors, {'34373d'})
            self.assertEqual(env.ui.events, before)

    def test_empty_enter_confirms_batch_during_manual_compact(self):
        from miniagent.commands import work
        with self.terminal() as env:
            ui = env.ui
            self.assertEqual(ui._pending_queue.delay, 3)
            ui._pending_queue.delay = 60
            queued, submitted = threading.Event(), threading.Event()
            def rendered(app, text):
                if len(ui._pending_inputs) == 2:
                    queued.set()
                if ui._pending_queue.waiting:
                    submitted.set()
            self.observe(ui, rendered)
            def compact(force, instructions):
                self.assertTrue(force)
                self.assertEqual(instructions, '保留测试')
                env.pipe.send_text('第一条\r第二条\r')
                self.wait(queued)
                return True
            def confirm():
                self.wait(submitted)
                env.pipe.send_text('\r')
            env.send(confirm)
            work(SimpleNamespace(ui=ui, connect=lambda: None, processes=None,
                                 agent=SimpleNamespace(compact=compact, client=None)), '/compact', '保留测试')
            self.assertEqual(ui.take_pending_inputs(), ['第一条', '第二条'])
            self.assertFalse(ui._stopping)

    def test_manual_compact_keeps_withdrawal_window(self):
        from miniagent.commands import work
        with self.terminal() as env:
            queued = threading.Event()
            self.observe(env.ui, lambda app, text: queued.set() if env.ui.has_pending_inputs() else None)
            def compact(force):
                self.assertTrue(force)
                env.pipe.send_text('撤回这条\r')
                self.wait(queued)
                return True
            def withdraw():
                self.wait(queued)
                env.pipe.send_text('\x1b[1;2D')
            env.send(withdraw)
            work(SimpleNamespace(ui=env.ui, connect=lambda: None, processes=None,
                                 agent=SimpleNamespace(compact=compact, client=None)), '/compact', '')
            self.assertEqual(env.ui._input_buffer.text, '撤回这条')
            self.assertFalse(env.ui.has_pending_inputs())

    def test_running_goal_panel_and_pause_never_enqueue_a_model_prompt(self):
        from miniagent import commands, goal_commands
        from miniagent.ui import TurnPaused
        with self.terminal() as env:
            ui = env.ui
            goal = dict(status="active", objective="Verify exports", origin=0, used=12)
            session = SimpleNamespace(viewer=False, data={"goal": goal}, messages=[])
            app = SimpleNamespace(ui=ui, session=session)
            ui.running_command = lambda text: commands.running(app, text)
            opened = threading.Event()
            def inspect(agent, text):
                info = agent.menu_window.render_info
                if info:
                    content = info.ui_content
                    rows = ["".join(part[1] for part in content.get_line(i)) for i in range(content.line_count)]
                    if any("Verify exports" in row for row in rows):
                        opened.set()
            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text("/goal status\r")
                self.wait(opened)
                self.assertIn("pause", goal_commands.choices(app))
                env.pipe.send_text("\r/goal pause\r")
            def work():
                self.wait(ui._cancel_event)
                ui.check_cancelled()
            self.observe(ui, inspect)
            env.send(keys)
            with self.assertRaises(TurnPaused):
                ui.run_action(work, allow_input=True)
            self.assertFalse(ui.has_pending_inputs())

    def test_usage_left_right_switches_pages_in_real_panel(self):
        from miniagent.panels import UsageTabs
        with self.terminal() as env:
            tabs = UsageTabs(SimpleNamespace(ui=env.ui), lambda app, key, panel: panel.print('page:' + key))
            events = {key: threading.Event() for key in ('summary', 'tools', 'windows', 'performance')}
            headers = {}

            def inspect(app, text):
                info = app.menu_window.render_info
                if info:
                    line = ''.join(part[1] for part in info.ui_content.get_line(0)).strip()
                    if line.startswith('page:'):
                        headers[line[5:]] = [window.render_info.ui_content.get_line(0)
                                             for window in app.layout.visible_windows if window.render_info]
                        events[line[5:]].set()

            def keys():
                self.wait(events['summary'])
                env.pipe.send_text('\x1b[C')
                self.wait(events['tools'])
                env.pipe.send_text('\x1b[D\x1b[D')
                self.wait(events['performance'])
                env.pipe.send_text('\x1b[D')
                self.wait(events['windows'])
                env.pipe.send_text('\r')

            self.observe(env.ui, inspect)
            env.send(keys)
            env.ui.show_panel(tabs.page(0))
            self.assertEqual(tabs.index, len(tabs.pages) - 2)
            lines = [''.join(part[1] for part in row) for row in headers['tools']]
            self.assertTrue(any('会话用量  2/5' in line and '工具' not in line for line in lines))
            self.assertTrue(any('【工具】' in line and '2/5' not in line for line in lines))
            self.assertEqual(tabs.heading(16), '会话用量  4/5')
            for width in (16, 36, 80):
                bar = tabs.bar(width)
                self.assertEqual([text for style, text in bar if style == 'class:tab-active'], ['【窗口】'])
                self.assertNotIn('4/5', ''.join(text for _, text in bar))
            self.assertFalse(env.ui.has_pending_inputs())

    def test_running_panel_and_shell_do_not_cancel_or_enqueue(self):
        from miniagent import commands
        with self.terminal() as env, patch('miniagent.local_shell.foreground_terminal', return_value=True), \
                patch('miniagent.local_shell._run', return_value=0) as shell:
            ui = env.ui
            controller = SimpleNamespace(ui=ui, workspace=Path.cwd())
            ui.running_command = lambda text: commands.running(controller, text)
            panel, confirm, done = [threading.Event() for _ in range(3)]

            def inspect(app, text):
                info = app.menu_window.render_info
                if info and info.ui_content.line_count > 2:
                    panel.set()
                if info and info.ui_content.line_count == 2:
                    confirm.set()
                if 'Shell 退出码 0' in text:
                    done.set()

            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text('/help\r')
                self.wait(panel)
                env.pipe.send_text('\r/shell\r')
                self.wait(confirm)
                shell.assert_not_called()
                env.pipe.send_text('\x1b[B\r')

            self.observe(ui, inspect)
            env.send(keys)
            ui.run_action(lambda: self.wait(done), allow_input=True)
            shell.assert_called_once()
            self.assertFalse(ui.has_pending_inputs())

    def test_running_task_accepts_followups_and_preserves_unsubmitted_draft(self):
        with self.terminal() as env:
            queued = threading.Event()
            drafted = threading.Event()
            reading = threading.Event()
            def rendered(app, text):
                if env.ui._pending_inputs == ['追加要求']:
                    queued.set()
                if app.current_buffer.text == '未提交草稿':
                    drafted.set()
                if env.ui._request and env.ui._request['kind'] == 'read':
                    reading.set()
            self.observe(env.ui, rendered)
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('追加要求\r')
                self.wait(queued)
                env.pipe.send_text('未提交草稿')
                self.wait(drafted)
            env.send(keys)
            env.ui.run_action(lambda: self.wait(drafted), allow_input=True)
            self.assertEqual(env.ui.take_pending_inputs(), ['追加要求'])
            def submit_draft():
                self.wait(reading)
                env.pipe.send_text('\r')
            env.send(submit_draft)
            self.assertEqual(env.ui.read(), '未提交草稿')

    def test_footer_updates_elapsed_during_work_and_hides_it_during_approval_and_idle(self):
        with self.terminal() as env:
            model_ticked, approval, tool, idle = [threading.Event() for _ in range(4)]

            def rendered(app, text):
                screen = app.renderer.last_rendered_screen
                footer = ''.join(cell.char for _, cell in sorted(screen.data_buffer[max(screen.data_buffer)].items()))
                if '正在请求模型' in footer and ' · 0s' not in footer:
                    self.assertRegex(footer, r'正在请求模型 · [1-9]\d*s')
                    model_ticked.set()
                elif '等待审批' in footer:
                    self.assertNotRegex(footer, r'等待审批 · \d+s')
                    approval.set()
                elif '正在执行工具' in footer and approval.is_set():
                    self.assertRegex(footer, r'正在执行工具 · [1-9]\d*s')
                    tool.set()
                elif '等待输入' in footer:
                    self.assertNotRegex(footer, r'等待输入 · \d+s')
                    idle.set()

            self.observe(env.ui, rendered)

            def action():
                self.wait(model_ticked)
                env.ui.tool('replace_text', {'path': 'file.txt', 'old_text': 'a', 'new_text': 'b'})
                self.assertTrue(env.ui.approve('file', 'preview'))
                self.wait(tool)
                env.ui.result({'ok': True})

            def keys():
                self.wait(approval)
                env.pipe.send_text('y')

            env.send(keys)
            env.ui.run_action(action)
            self.wait(idle)

    def test_running_ctrl_c_clears_only_draft_then_esc_returns_to_task(self):
        with self.terminal() as env:
            env.ui.release = self.fail
            drafted, cleared, opened, continued = [threading.Event() for _ in range(4)]
            ui = env.ui
            def rendered(app, text):
                info = app.menu_window.render_info
                if ui._input_buffer.text == '草稿':
                    drafted.set()
                elif info and app.menu_window in app.renderer._last_screen.visible_windows_to_write_positions:
                    rows = [''.join(item[1] for item in info.ui_content.get_line(i)) for i in range(info.ui_content.line_count)]
                    if len(rows) == 2 and '› 1. 取消任务' in rows[0] and '2. 退出' in rows[1]:
                        opened.set()
                elif opened.is_set() and ui._input_buffer.text == '新草稿':
                    continued.set()
                elif drafted.is_set() and not ui._input_buffer.text:
                    cleared.set()
            self.observe(ui, rendered)
            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text('排队内容\r草稿')
                self.wait(drafted)
                env.pipe.send_text('\x03')
                self.wait(cleared)
                self.assertFalse(ui._cancel_event.is_set())
                self.assertFalse(opened.is_set())
                env.pipe.send_text('\x03')
                self.wait(opened)
                env.pipe.send_text('\x1b新草稿')
            env.send(keys)
            ui.run_action(lambda: self.wait(continued), allow_input=True)
            self.assertEqual(ui.take_pending_inputs(), ['排队内容'])
            self.assertEqual(ui._input_buffer.text, '新草稿')

    def test_running_menu_background_closes_ui_and_keeps_worker(self):
        with self.terminal() as env:
            opened, released = threading.Event(), threading.Event()
            ui = env.ui
            ui.release = released.set

            def rendered(app, text):
                info = app.menu_window.render_info
                if info and info.ui_content.line_count == 3:
                    rows = [''.join(item[1] for item in info.ui_content.get_line(i)) for i in range(3)]
                    if '› 1. 取消任务' in rows[0] and '2. 后台运行' in rows[1] and '3. 退出' in rows[2]:
                        opened.set()

            self.observe(ui, rendered)
            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text('\x03')
                self.wait(opened)
                env.pipe.send_text('\x1b[B\r')
            env.send(keys)
            def action():
                self.wait(released)
                self.assertFalse(ui._cancel_event.is_set())
                self.assertFalse(ui.approve('shell', 'needs approval'))
                return 'finished'
            self.assertEqual(ui.run_action(action, allow_input=True), 'finished')
            self.assertTrue(ui.detached)

    def test_cancel_task_preserves_another_turn_process(self):
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import python_commands
        python_command = python_commands(self)
        with self.terminal() as env, tempfile.TemporaryDirectory() as temp, ProcessManager(
                Path(temp), lambda *args: True, env.ui.redact) as manager:
            command = python_command('import time; time.sleep(10)')
            other = manager.run(command, background=True)['job_id']
            started = threading.Event()
            current = []
            def action():
                env.ui._cancel_event.job_ids = set()
                current.append(manager.run(command, background=True)['job_id'])
                started.set()
                self.wait(env.ui._cancel_event)
            env.send(lambda: (self.wait(started), env.pipe.send_text('\x03\r')))
            with self.assertRaises(KeyboardInterrupt):
                env.ui.run_action(action, processes=manager, allow_input=True)
            self.assertEqual(manager.display_status(current[0])['status'], 'cancelled')
            self.assertFalse(manager.display_status(other)['complete'])

    def test_running_menu_exit_stops_worker_and_requests_exit(self):
        with self.terminal() as env:
            ui = env.ui
            ui.release = self.fail
            env.send(lambda: (self.wait(ui._ui_ready), env.pipe.send_text('\x03\x1b[A\r')))
            with self.assertRaises(KeyboardInterrupt):
                ui.run_action(lambda: self.wait(ui._cancel_event), allow_input=True)
            self.assertTrue(ui.exit_requested)
            self.assertFalse(ui.detached)

    def test_running_menu_expires_when_action_finishes(self):
        with self.terminal() as env:
            opened = threading.Event()
            self.observe(env.ui, lambda app, text: opened.set() if app.menu_window.render_info else None)
            env.send(lambda: (self.wait(env.ui._ui_ready), env.pipe.send_text('\x03')))
            env.ui.run_action(lambda: self.wait(opened), allow_input=True)
            env.pipe.send_text('next\r')
            self.assertEqual(env.ui.read(), 'next')

    def test_cancel_keeps_queued_followup_for_next_interactive_turn(self):
        from miniagent.ui import TurnPaused
        with self.terminal() as env:
            queued = threading.Event()
            self.observe(env.ui, lambda app, text: queued.set()
                         if env.ui._pending_inputs == ['continue later'] else None)
            def keys():
                self.wait(env.ui._ui_ready)
                env.pipe.send_text('continue later\r')
                self.wait(queued)
                env.pipe.send_text('\x1b')
            env.send(keys)
            with self.assertRaises(TurnPaused):
                env.ui.run_action(lambda: self.wait(env.ui._cancel_event), allow_input=True)
            self.assertEqual(env.ui.read(), 'continue later')
            self.assertEqual(env.ui.take_pending_inputs(), [])

    def test_ctrl_t_during_execution_expands_previous_arguments_and_result(self):
        with self.terminal() as env:
            ui = env.ui
            argument = "参数argument" * 240
            prior_output = "first-result-marker\nsecond\nthird\nfourth\nfifth"
            ui.tool("run_command", {"command": argument})
            ui.result({"ok": True, "exit_code": 0, "output": prior_output})
            summary, expanded, release = threading.Event(), threading.Event(), threading.Event()
            env.releases.append(release)
            frames = []

            def rendered(app, text):
                frames.append(text)
                if not ui.detailed and "List current" in text:
                    summary.set()
                if ui.detailed and argument in text and "first-result-marker" in text:
                    expanded.set()
            self.observe(ui, rendered)

            def action():
                ui.tool("list_directory", {"path": "current"})
                self.wait(release)
                ui.result({"ok": True, "entries": []})
                return "finished"

            def keys():
                self.wait(summary)
                env.pipe.send_text("\x14")
                self.wait(expanded)
                release.set()
            env.send(keys)
            self.assertEqual(ui.run_action(action), "finished")
            self.assertTrue(ui.detailed)
            self.assertTrue(any("first-result-marker" not in frame and "List current" in frame for frame in frames))
            self.assertIn(argument, "\n".join(frames))

    def test_foreground_command_rolls_output_before_returning(self):
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import STARTUP_TIMEOUT, python_commands
        python_command = python_commands(self)

        with self.terminal(timeout=STARTUP_TIMEOUT + 6) as env, tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            frames = []
            def rendered(app, text):
                if 'phase-one' in text and not frames:
                    frames.append(text)
                    (root / 'next').touch()
                elif 'phase-four' in text and len(frames) == 1:
                    frames.append(text)
                    (root / 'finish').touch()

            self.observe(env.ui, rendered)
            command = python_command(
                "import time, pathlib\nprint('phase-one', flush=True)\n"
                "while not pathlib.Path('next').exists(): time.sleep(.01)\n"
                "print('phase-two\\nphase-three\\nphase-four', flush=True)\n"
                "while not pathlib.Path('finish').exists(): time.sleep(.01)")
            with ProcessManager(root, lambda *a: True, env.ui.redact) as manager:
                def run():
                    env.ui.tool('run_command', {'command': 'progress probe'})
                    result = manager.run(command, timeout=STARTUP_TIMEOUT)
                    env.ui.result(result)
                    return result
                result = env.ui.run_action(run, processes=manager)
            self.assertTrue(result['ok'], result)
            self.assertNotIn('phase-one', frames[1])
            self.assertIn('phase-two', frames[1])
            self.assertIn('phase-one', result['output'])

    def test_escape_keeps_foreground_command_and_continue_observes_it_once(self):
        import json
        from miniagent.core import Agent
        from miniagent.processes import ProcessManager
        from miniagent.sessions import Session, validate_and_repair
        from miniagent.tools import ToolRegistry
        from miniagent.ui import TurnPaused
        from tests.test_core import ScriptedClient, call, completion
        from tests.process_fixtures import STARTUP_TIMEOUT, python_commands
        python_command = python_commands(self)

        with self.terminal(timeout=STARTUP_TIMEOUT + 10) as env, tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ui = env.ui
            ready = threading.Event()
            track = ui._track_job
            def started(job_id):
                track(job_id)
                ready.set()
            ui._track_job = started
            def keys():
                self.wait(ready)
                env.pipe.send_text("\x1b")
            command = python_command("from pathlib import Path;import time;open('once','a').write('x')"
                                     "\nwhile not Path('finish').exists(): time.sleep(.01)\nprint('observed')")
            launch = call('launch', json.dumps({'command': command, 'timeout': max(10, STARTUP_TIMEOUT)}), 'run_command')
            client = ScriptedClient([completion(None, [launch]), completion('verified')])
            session = Session(root, 'custom', 'fake', save=False)
            with ProcessManager(root, lambda *args: True, ui.redact) as manager:
                tools = ToolRegistry(root, manager, ui.approve, ui.redact)
                agent = Agent(client, session, tools, [], ui)
                env.send(keys)
                with self.assertRaises(TurnPaused):
                    ui.run_action(lambda: agent.run('verify', interactive=True), processes=manager)
                job, = manager.list_jobs()
                self.assertEqual(job['status'], 'running')
                self.assertEqual(session.data['active_turn']['jobs'], [job['job_id']])
                # A second Escape while automatically waiting must leave the same job attached.
                waiting = threading.Event()
                wait_until = manager._wait_until
                def wait_again(*args):
                    waiting.set()
                    return wait_until(*args)
                with patch.object(manager, '_wait_until', wait_again):
                    env.send(lambda: (self.wait(waiting), env.pipe.send_text("\x1b")))
                    with self.assertRaises(TurnPaused):
                        ui.run_action(lambda: agent.run(interactive=True), processes=manager)
                self.assertEqual([row['job_id'] for row in manager.list_jobs()], [job['job_id']])
                self.assertEqual(manager.display_status(job['job_id'])['status'], 'running')
                (root / 'finish').touch()
                self.assertTrue(manager.wait_for_job(job['job_id'], STARTUP_TIMEOUT * 1000))
                self.assertTrue(manager.list_jobs()[0]['complete'])
                self.assertTrue(manager.completion_blockers())
                self.assertTrue(ui.run_action(lambda: agent.run(interactive=True), processes=manager))
                self.assertFalse(manager.completion_blockers())
                self.assertEqual((root / 'once').read_text(encoding='utf-8'), 'x')
                self.assertIn('observed', client.requests[-1]['messages'][-1]['content'])
                self.assertEqual([m['content'] for m in session.messages if m['role'] == 'user'], ['verify'])
                self.assertEqual(validate_and_repair(session.messages), session.messages)

    def test_ctrl_c_cancels_worker_and_returns_to_next_input(self):
        from miniagent.processes import ProcessManager
        from tests.process_fixtures import python_commands
        python_command = python_commands(self)
        with self.terminal() as env, tempfile.TemporaryDirectory() as temp, ProcessManager(
                Path(temp), lambda *args: True, env.ui.redact) as manager:
            job = manager.run(python_command('import time; time.sleep(10)'), background=True)
            ready, cancelled = threading.Event(), threading.Event()
            self.observe(env.ui, lambda app, text: ready.set() if "Run waiting" in text else None)

            def action():
                env.ui.tool("run_command", {"command": "waiting"})
                self.wait(env.ui._cancel_event)
                try:
                    env.ui.check_cancelled()
                except KeyboardInterrupt:
                    cancelled.set()
                    raise

            def keys():
                self.wait(ready)
                env.pipe.send_text("\x03\r")
            env.send(keys)
            with self.assertRaises(KeyboardInterrupt):
                env.ui.run_action(action, processes=manager)
            self.assertEqual(manager.display_status(job['job_id'])['status'], 'cancelled')
            self.assertTrue(cancelled.is_set())
            app = env.ui._app
            self.assertTrue(app.is_running)
            self.assertIsNone(env.ui.current_tool)
            env.pipe.send_text("继续 next\r")
            self.assertEqual(env.ui.read(), "继续 next")
            self.assertIs(env.ui._app, app)
