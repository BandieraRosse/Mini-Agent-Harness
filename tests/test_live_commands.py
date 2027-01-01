"""Running commands use local overlays or the single session writer, never the prompt."""
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import commands, goals, images, live_action
from miniagent.api import ChatClient
from miniagent.input import SlashCompleter
from miniagent.sessions import Session
from tests.storage_case import StorageCase
from tests.terminal_case import LiveTerminalCase
from tests.test_core import call, completion
from tests.test_images import png
from tests.test_retry import answer, busy
from tests.test_processes import shell_python_command


class LiveCommandTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.root = Path(os.environ['MINIAGENT_HOME']).resolve() / 'work'
        self.root.mkdir()
        self.app = app = self.terminal_app(self.root, '--no-auto-title', '--trust')
        app.manager.prepare_write()
        self.ui = app.ui
        self.action = self.ui._cancel_event = live_action.ActionEvent(app.agent.client)
        self.ui._busy = self.ui._accept_followups = True
        self.ui._pending_queue.delay = 0
        self.run_local = self.ui.running_command

    def test_menu_prefix_and_arguments_share_dispatch_boundary(self):
        completer = SlashCompleter()
        commands.bind_completer(self.app, completer)
        def choices(text):
            doc = SimpleNamespace(text=text, text_before_cursor=text, text_after_cursor='')
            return [c.text for c in completer.get_completions(doc, None)]
        self.assertIn('/diff', choices('/'))
        self.assertIn('/cancel', choices('/can'))
        self.assertEqual(choices('/ap'), ['/approval'])
        self.assertEqual(choices('/api '), [])
        self.assertEqual(choices('/new'), [])
        self.assertEqual(choices('/go'), ['/goal'])
        self.ui._busy = False
        self.assertEqual(choices('/new'), ['/new'])
        self.assertIn('responses', choices('/api '))

    def test_model_switch_and_modes_are_applied_between_requests(self):
        app = self.app
        first = app.agent.client
        later = []
        def make(config):
            client = Mock(config=config, complete=Mock(return_value=completion()))
            later.append(client)
            return client
        def initial(*args, **kwargs):
            self.run_local('/model deepseek-v4-pro high')
            self.run_local('/search off')
            self.run_local('/settings')['select']('thinking')['select']('summary')
            self.run_local('/rename revised')
            self.run_local('/save')
            self.assertIs(app.agent.client, first)
            self.assertNotEqual(app.session.data.get('title'), 'revised')
            return completion(None, [call('job', '{}', 'list_directory')])
        with patch.object(app, 'make_client', side_effect=make), patch.object(first, 'complete', side_effect=initial):
            self.assertTrue(app.agent.run('hello'))
        self.assertEqual(app.session.data['title'], 'revised')
        self.assertEqual(app.config.model, 'deepseek-v4-pro')
        self.assertEqual(app.config.reasoning_effort, 'high')
        self.assertEqual(self.ui.thinking_display, 'summary')
        self.assertFalse(app.agent.tools.search_enabled)
        self.assertIs(self.action.client, later[-1])
        self.assertIs(later[-1].cancel_event, self.action)
        later[-1].complete.assert_called_once()
        roles = [m['role'] for m in app.session.messages]
        self.assertEqual(roles, ['user', 'assistant', 'tool', 'assistant'])

    def test_menu_effort_reaches_next_review_and_retry_without_new_prompt(self):
        self.check_effort('/model')

    def test_thinking_reaches_next_review_and_retry_without_new_prompt(self):
        self.check_effort('/thinking')
        self.assertEqual(self.app.config.model, 'deepseek-v4-pro')
        self.assertEqual(self.ui.thinking_display, 'auto')

    def check_effort(self, command):
        app = self.app
        app.key = 'offline-test'
        app.interactive = True
        app.change_model('deepseek-v4-pro none')
        self.action.bind_client(app.agent.client, app.session)
        sent = []
        def send(request):
            payload = json.loads(request.data)
            sent.append((payload['reasoning']['effort'], bool(payload.get('tools'))))
            if len(sent) in (1, 3):
                return busy()
            if len(sent) == 2:
                menu = self.run_local(command)
                if command == '/model':
                    menu = menu['select'](app.config.model)
                menu['select'](next(value for value, label in menu['options'] if label == 'high' or value == 'high'))
                self.run_local('/rename later')
                return answer('done')
            return answer('{"status":"complete","reason":"verified"}')
        def wait(delay):
            level = 'low' if len(sent) == 1 else 'max'
            self.run_local(('/model deepseek-v4-pro ' if command == '/model' else '/thinking ') + level)
        with patch.object(ChatClient, '_completion_response', side_effect=send), \
                patch.object(ChatClient, '_sleep_retry', side_effect=wait):
            self.assertTrue(goals.pursue(app.agent, 'test'))
        self.assertEqual(sent, [('none', True), ('low', True), ('high', False), ('max', False)])
        self.assertNotEqual(app.session.data.get('title'), 'later')
        self.assertEqual([m['role'] for m in app.session.messages], ['user', 'assistant'])

    def test_settings_permissions_and_failed_changes_do_not_interrupt_task(self):
        self.run_local('/permissions')['select']('read-only')
        self.assertFalse(self.ui.approve('file', 'edit'))
        self.assertFalse(self.app.agent.tools.execute('send_message', {'target': 'a', 'message': 'b'})['ok'])
        self.run_local('/approval ask')
        self.ui.approval_rules.add(('shell', 'echo test'))
        self.assertIn('echo test', self.run_local('/permissions rules')['panel'].text())
        self.run_local('/permissions reset')
        self.assertFalse(self.ui.approval_rules)
        for text in ('/api chat', '/settings credentials', '/new', '/provider openai', '/model refresh',
                     '/thinking summary', '/thinking high extra'):
            with self.assertRaises(ValueError):
                self.run_local(text)
        self.run_local('/settings')['select']('disconnect')['select']('exit')
        self.run_local('/model unlisted-name')
        with patch.object(self.ui, 'error') as error:
            self.action.finish(self.ui, True)
            error.assert_called_once()
        self.assertEqual(self.app.preferences.data['terminal']['disconnect'], 'exit')
        self.assertNotEqual(self.app.config.model, 'unlisted-name')

    def test_mixed_media_and_incompatible_switch_keep_the_original_client(self):
        app = self.app
        previous = app.agent.client
        with patch('miniagent.commands.read_media', return_value=[png()] * 4):
            self.run_local('/image paste')()['apply']()
            with self.assertRaisesRegex(ValueError, '4 个'):
                self.run_local('/media screenshot')()['apply']()
        self.run_local('/model')['select']('deepseek-v4-pro')['select']('deepseek-v4-pro high')
        with patch.object(self.ui, 'error') as error:
            self.action.drain(self.ui)
            self.assertIn('媒体', error.call_args.args[0])
        self.assertIs(app.agent.client, previous)
        self.run_local('/media clear')
        self.assertEqual(self.ui._pending_queue.media_count(), 0)
        self.assertEqual(self.action.media_reserved, 0)

    def test_compact_coalesces_and_never_replays_after_interruption(self):
        with patch.object(self.app.agent, 'compact') as compact:
            self.run_local('/compact earlier')
            self.run_local('/compact keep decisions')
            compact.assert_not_called()
            self.action.drain(self.ui)
            compact.assert_called_once_with(force=True, instructions='keep decisions')
            self.run_local('/compact abandoned')
            self.action.set()
            self.action.finish(self.ui, False)
            compact.assert_called_once()

    def test_followup_during_scheduled_compression_joins_the_next_request(self):
        def compact(force=False, **options):
            if force:
                self.ui._pending_queue.enqueue('arrived while compressing')
            return force
        self.run_local('/compact keep decisions')
        with patch.object(self.app.agent, 'compact', side_effect=compact), \
                patch.object(self.app.agent.client, 'complete', return_value=completion()) as request:
            self.assertTrue(self.app.agent.run('original'))
        request.assert_called_once()
        self.assertIn('arrived while compressing', [m['content'] for m in request.call_args.args[0]])

    def test_send_and_cancel_are_not_model_calls_or_terminal_observations(self):
        target = Session(self.root, 'deepseek', 'model')
        self.addCleanup(target.close)
        target.append({'role': 'user', 'content': 'target'})
        self.app.session.append({'role': 'user', 'content': 'source'})
        self.run_local('/send ' + target.data['id'] + ' hello peer')
        manager = self.app.processes
        started = manager.run(shell_python_command('import time; time.sleep(30)'), background=True)
        identifier = started['job_id']
        jobs = self.run_local('/jobs')
        self.assertIn(identifier, dict(jobs['refresh']()))
        confirm = jobs['select'](identifier)
        self.assertFalse(manager.display_status(identifier)['complete'])
        confirm['select']('yes')
        self.action.finish(self.ui, True)
        self.assertEqual(manager.completion_blockers()[0]['status'], 'unobserved')
        result = manager.poll(identifier)
        self.assertEqual(result['status'], 'cancelled')
        self.assertIn('user', result['error'])
        self.assertFalse(manager.completion_blockers())
        from miniagent.mailbox import folder
        files = list(folder(target, target.data['id']).glob('*.json'))
        self.assertTrue(any('hello peer' in p.read_text(encoding='utf-8') for p in files))
        self.assertEqual(len(self.app.session.messages), 1)

    def test_media_follows_only_its_local_message_even_after_withdraw(self):
        queue = self.ui._pending_queue
        app = self.app
        (self.root / 'sample.png').write_bytes(png())
        def attach():
            self.run_local('/media sample.png')()['apply']()
        def first(*args, **kwargs):
            attach()
            queue.enqueue('other window')
            queue.enqueue_local('withdraw')
            self.assertTrue(queue.withdraw(Mock()))
            self.assertEqual(queue.media, [png()])
            queue.enqueue_local('one')
            attach()
            queue.enqueue_local('two')
            return completion()
        requests = []
        def reply(messages, *args, **kwargs):
            requests.append(messages)
            return first() if len(requests) == 1 else completion()
        with patch.object(app.agent.client, 'complete', side_effect=reply):
            self.assertTrue(app.agent.run('start'))
        media = [m for m in requests[1] if m.get('input_images')]
        self.assertEqual([m['content'].splitlines()[0] for m in media], ['one', 'two'])
        self.assertEqual(images.active_count(app.session), 0)
        self.assertEqual(images.reserve(app.session), 0)
        self.assertEqual(queue.media_count(), 0)


class LiveMenuTests(LiveTerminalCase):
    def test_live_permission_picker_and_diff_do_not_enqueue_slash_commands(self):
        with self.terminal() as env:
            ui = env.ui
            app = SimpleNamespace(ui=ui)
            ui.running_command = lambda text: commands.running(app, text)
            opened, preview, done = [threading.Event() for _ in range(3)]
            def inspect(sender, text):
                if ui.has_pending_inputs():
                    done.set()
                info = sender.menu_window.render_info
                if info:
                    content = info.ui_content
                    rendered = ''.join(part[1] for i in range(content.line_count) for part in content.get_line(i))
                    if 'modified.txt' in rendered:
                        opened.set()
                    if 'diff content' in rendered:
                        preview.set()
            def keys():
                self.wait(ui._ui_ready)
                env.pipe.send_text('/permissions\r\x1b[B\x1b[B\r/diff\r')
                self.wait(opened)
                env.pipe.send_text('\r')
                self.wait(preview)
                env.pipe.send_text('\rnext\r')
            from miniagent.panels import Panel
            panel = Panel('diff', ui._safe)
            panel.print('diff content')
            self.observe(ui, inspect)
            with patch('miniagent.workspace_diff._options', return_value=[('path', 'modified.txt')]), \
                    patch('miniagent.workspace_diff._preview', return_value=panel):
                env.send(keys)
                ui.run_action(lambda: self.wait(done), allow_input=True)
            self.assertEqual(ui.approval, 'read-only')
            self.assertEqual(ui.take_pending_inputs(), ['next'])
