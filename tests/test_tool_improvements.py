"""Regression cases for tool failure recovery and archive diagnostics."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import __version__, budget, shell_info, usage
from miniagent.command_output import find_retained
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.processes import ProcessManager
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry, web
from miniagent.tools.dispatch import track_job
from tests.process_fixtures import python_commands
from tests.storage_case import StorageCase


def edit(old, new, **extra):
    return dict(old_text=old, new_text=new, **extra)


class ToolCase(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.approve = Mock(return_value=True)
        self.manager = ProcessManager(self.root, self.approve, str)
        self.addCleanup(self.manager.close)
        self.tools = ToolRegistry(self.root, self.manager, self.approve, str)
        self.path = self.root / 'sample.txt'

    def call(self, name, **kwargs):
        return self.tools.execute(name, kwargs)


class CommandTests(ToolCase):
    def test_steps_preserve_nonzero_even_when_continuing(self):
        args = dict(command='exit 7', then=['exit 0'])
        stopped = self.call('run_command', **args)
        self.assertEqual((stopped['exit_code'], stopped['remaining_steps']), (7, 1))
        self.assertEqual(self.approve.call_count, 1)
        result = self.call('run_command', continue_on_error=True, **args)
        self.assertFalse(result['ok'])
        self.assertEqual(result['exit_code'], 7)
        self.assertEqual([s['exit_code'] for s in result['steps']], [7, 0])
        self.assertEqual(self.approve.call_count, 3)
        self.assertFalse(self.manager.completion_blockers())
        projected = budget.model_observation(dict(content=json.dumps(result)), 'run_command')
        self.assertEqual(budget.parse_observation(projected['content'])[0]['steps'], result['steps'])
        text = ''.join(t for _, t in tool_fragments(ToolRecord('run_command', args, result), detailed=True))
        self.assertIn('exit 7', text)
        self.assertIn('exit 0', text)

    def test_no_execution_before_validation_or_after_denial(self):
        for options in (dict(background=True), dict(sudo=True), dict(purpose='service'), dict(yield_time_ms=0),
                        dict(then=[]), dict(then=[' ']), dict(then=[1]), dict(then=['ok'] * 8),
                        dict(then=['a' * (2 * 1024 * 1024)]), dict(max_output_bytes=300)):
            args = dict(command='exit 0', then=['exit 1'])
            self.assertEqual(self.call('run_command', **(args | options))['error_code'], 'INVALID_ARGUMENT')
        self.approve.assert_not_called()
        self.approve.side_effect = [True, False]
        result = self.call('run_command', command='exit 0', then=['exit 1', 'exit 2'], continue_on_error=True)
        self.assertEqual(result['error_code'], 'APPROVAL_DENIED')
        self.assertEqual(result['remaining_steps'], 1)
        self.assertEqual(self.approve.call_count, 2)
        self.assertEqual(len(self.manager._jobs), 1)

    def test_live_job_and_shared_limits(self):
        initial = dict(ok=False, complete=True, job_id='first', exit_code=8, error_code='COMMAND_FAILED')
        live = dict(ok=True, complete=False, job_id='second', purpose='task')
        with patch.object(self.manager, 'run', side_effect=[initial, live]) as run:
            result = self.call('run_command', command='first', then=['second', 'third'], timeout=8,
                               max_output_bytes=900, continue_on_error=True)
        self.assertFalse(result['ok'])
        self.assertFalse(result['complete'])
        self.assertEqual(result['remaining_steps'], 1)
        self.assertLessEqual(run.call_args.kwargs['timeout'], run.call_args_list[0].kwargs['timeout'])
        self.assertEqual(run.call_args.kwargs['max_output_bytes'], 300)
        data = {'active_turn': {'jobs': []}}
        track_job(data, 'run_command', result)
        self.assertEqual(data['active_turn']['jobs'], ['second'])

    def test_find_and_bad_offset_preserve_utf8_cursor_and_failure(self):
        cmd = python_commands(self)("import sys; sys.stdout.buffer.write(('中FAIL中FAIL').encode()); sys.exit(3)")
        result = self.call('run_command', command=cmd)
        job = result['job_id']

        def poll(**kw):
            return self.call('poll_command', job_id=job, **kw)

        self.assertEqual(poll(offset=1)['next_offset'], 0)
        self.assertEqual(poll(offset=99)['next_offset'], 14)
        first = poll(find='FAIL')
        self.assertEqual((first['match_offset'], first['next_match_offset']), (3, 7))
        self.assertEqual(first['exit_code'], 3)
        self.assertEqual(poll(find='FAIL', offset=7)['match_offset'], 10)
        self.assertFalse(poll(find='missing')['found'])
        self.assertEqual(poll(find='x', offset=8)['next_offset'], 7)
        self.assertEqual(poll(find='x', wait='completion')['error_code'], 'INVALID_ARGUMENT')
        self.assertEqual(poll()['output'], '')
        self.assertFalse(ToolRecord('poll_command', dict(find='x')).is_wait_only())
        split = SimpleNamespace(output=b'xxab', tail=b'cdxx', total_bytes=20)
        self.assertIsNone(find_retained(split, b'abcd', 0))
        self.assertEqual(find_retained(split, b'xx', 3), 18)

    def test_environment_and_failure_hints(self):
        with patch('miniagent.shell_info.shutil.which', return_value=None):
            text = shell_info.shell_context('powershell.exe')
        self.assertIn('no &&', text)
        self.assertIn('search_text', text)
        self.assertEqual(shell_info.shell_info('7/pwsh.exe')['shell_version'], '7')
        self.assertIn('max_output_bytes', shell_info.failure_hint('powershell.exe', 4294967295, ''))
        self.assertIn('quotes', shell_info.failure_hint('pwsh', 1, 'ParserError'))
        self.assertIsNone(shell_info.failure_hint('sh', 1, 'ParserError'))


class EditAndPagingTests(ToolCase):
    def batch(self, *items, **kwargs):
        return self.call('edit_file', path=self.path.name, edits=list(items), **kwargs)

    def test_correct_one_anchor_and_commit_all(self):
        original = b'alpha\r\nname\r\nname\r\n'
        self.path.write_bytes(original)
        failure = self.batch(edit('alpha', 'A'), edit('name', 'B'))
        self.assertEqual(failure['reason'], 'ambiguous')
        self.assertEqual(failure['failed_indices'], [1])
        self.assertFalse(failure['recovery']['requires_reread'])
        self.assertEqual(self.path.read_bytes(), original)
        self.approve.assert_not_called()
        token = failure['reuse']
        corrected = edit('name', 'B', line=3)
        result = self.batch(corrected, reuse=token)
        self.assertEqual(result['edits_applied'], 2)
        self.assertEqual(self.path.read_bytes(), b'A\r\nname\r\nB\r\n')
        self.approve.assert_called_once()
        self.assertFalse(self.batch(corrected, reuse=token)['ok'])

    def test_retry_cannot_bypass_approval_or_file_state(self):
        original = b'alpha beta'
        self.path.write_bytes(original)
        for scenario in ('overlap', 'denial', 'changed'):
            token = self.batch(edit('alpha', 'A'), edit('missing', 'B'))['reuse']
            if scenario == 'changed':
                self.path.write_bytes(b'changed')
            self.approve.return_value = False
            retry = self.batch(edit('alpha beta' if scenario == 'overlap' else 'beta', 'B'), reuse=token)
            if scenario == 'denial':
                self.assertEqual(retry['error_code'], 'APPROVAL_DENIED')
            else:
                self.assertEqual(retry['reason'], 'file_changed' if scenario == 'changed' else 'overlap')
            self.assertEqual(self.path.read_bytes(), b'changed' if scenario == 'changed' else original)
        self.approve.assert_called_once()

    def test_corrections_cannot_cross_turns_or_replace_user_edits_during_approval(self):
        self.path.write_bytes(b'one two')
        self.tools.bind_session(SimpleNamespace(data={'id': 'a', 'active_turn': {'start': 1}}))
        token = self.batch(edit('one', 'a'), edit('tow', 'b'))['reuse']
        self.tools.session.data['active_turn']['start'] = 2
        self.assertFalse(self.batch(edit('two', 'b'), reuse=token)['ok'])
        self.approve.assert_not_called()
        token = self.batch(edit('one', 'a'), edit('tow', 'b'))['reuse']
        self.approve.side_effect = lambda *_: bool(self.path.write_bytes(b'concurrent'))
        self.assertEqual(self.batch(edit('two', 'b'), reuse=token)['reason'], 'file_changed')
        self.assertEqual(self.path.read_bytes(), b'concurrent')

    def test_line_is_a_constraint_and_preview_does_not_imply_full_context(self):
        self.path.write_bytes(b'alpha\nbeta beta\n')
        self.assertEqual(self.batch(edit('alpha', 'A', line=2))['reason'], 'not_found')
        self.assertEqual(self.batch(edit('beta', 'B', line=2))['reason'], 'ambiguous')
        self.assertEqual(self.batch(edit('alpha', 'A', line=True))['error_code'], 'INVALID_ARGUMENT')
        self.assertTrue(self.batch(edit('alpha', 'A', line=22))['recovery']['requires_reread'])
        self.path.write_bytes(b'alphabet\n' + b'line text\n' * 100)
        result = self.batch(edit('alphabett', 'A'))
        self.assertEqual(result['recovery']['action'], 'correct_anchors')
        message = dict(role='tool', content=json.dumps(result), tool_call_id='abc')
        preview = budget.preview_result(budget.model_observation(message, 'edit_file'), 20)
        meta = json.loads(preview['content'])
        self.assertTrue(meta['context_truncated'])
        self.assertTrue(meta['recovery']['requires_reread'])

    def test_requested_default_and_budget_boundaries(self):
        self.path.write_bytes(b'line\n' * 300)
        args = dict(path=self.path.name)
        self.assertEqual(self.call('read_file', **args)['cut_reason'], 'default_lines')
        self.assertEqual(self.call('read_file', limit=1, **args)['cut_reason'], 'requested_lines')
        self.assertEqual(self.call('search_text', query='line', limit=1, **args)['cut_reason'], 'requested_limit')
        self.assertEqual(self.call('search_text', query='line')['cut_reason'], 'default_limit')
        self.path.write_bytes(('中' * 9000).encode())
        result = self.call('read_file', **args)
        self.assertEqual(result['cut_reason'], 'tokens')
        self.assertGreater(result['next_column'], 0)
        with patch('miniagent.tools.files.READ_FILE_DEFAULT_MAX_CHARS', 20):
            self.assertEqual(self.call('read_file', **args)['cut_reason'], 'chars')


class SearchTests(ToolCase):
    def test_google_domain_labels_do_not_override_summary(self):
        data = dict(searched=True, queries=['python', 'asyncio'], summary='Python asyncio guide')
        for sources in ([], [dict(url='https://example.org/redirect', title='python.org')]):
            result, _, _ = web._format_google_result(dict(data, sources=sources), 'Python asyncio', None, 5, 'auto', str)
            self.assertEqual(result['quality'], 'good')
            self.assertEqual(result['source_relevance'], 'unknown' if sources else 'empty')
            self.assertEqual(result['sources_available'], bool(sources))
            self.assertTrue(result['summary_available'])
            self.assertEqual((result['request_count'], result['query_count']), (1, 2))
        result, _, _ = web._format_google_result(data, 'unrelated', None, 5, 'auto', str)
        self.assertEqual(result['quality'], 'irrelevant')
        result, empty, _ = web._format_google_result(data, 'python', ['example.org'], 5, 'auto', str)
        self.assertTrue(empty)
        self.assertIsNone(result)

    def test_fallback_separates_provider_attempts_and_domain_filter(self):
        self.tools.search_enabled = True
        self.tools.search_mode = 'auto'
        client = Mock()
        client.config.is_gemini = True
        client.native_web_search.return_value = dict(searched=True, queries=['a', 'b'], summary='off-domain')
        self.tools.native_search_client = lambda: client
        with patch.object(web, '_request', side_effect=web.ToolError('HTTP 403', 'WEB_ERROR')):
            result = self.call('web_search', query='Python', domains=['python.org'])
        self.assertEqual(result['provider'], 'bing')
        self.assertEqual(result['prior_search']['provider'], 'google')
        self.assertEqual(result['prior_search']['request_count'], 1)
        self.assertNotIn('off-domain', str(result))
        self.assertFalse(result['ok'])

    def test_bing_redirects_reapprove_and_count_against_budget(self):
        self.tools.search_enabled = True
        self.tools.search_mode = 'bing'
        redirect = ('https://cn.bing.com/search?q=Python', None, '')
        xml = '<rss><channel><item><link>https://python.org/</link><title>Python</title></item></channel></rss>'
        with patch.object(web, '_request', side_effect=[redirect, (None, 'text/xml', xml)]):
            result = self.call('web_search', query='Python')
        self.assertEqual((result['request_count'], result['query_count']), (2, 1))
        self.assertEqual(self.approve.call_count, 2)
        with patch.object(web, '_request', return_value=redirect) as request:
            self.assertEqual(self.call('web_search', query='Python')['error_code'], 'WEB_ERROR')
            self.assertEqual(request.call_count, 3)
        for bad in ('https://bing.com.example.org/search', 'http://bing.com/search', 'https://bing.com/account'):
            with patch.object(web, '_request', return_value=(bad, None, '')) as request:
                self.assertFalse(self.call('web_search', query='Python')['ok'])
                request.assert_called_once()


class ArchiveTests(ToolCase):
    def session(self):
        session = Session(self.root, 'deepseek', 'test')
        self.addCleanup(session.close)
        return session

    def test_versions_survive_resume_and_prefix_resolution(self):
        first = self.session()
        with patch('miniagent.sessions.__version__', '0.6.24'):
            first.append(dict(role='user', content='start'))
            first.append(dict(role='assistant', content='done'))
        key = first.data['id']
        first.close()
        second = self.session().load(key[:15])
        self.assertEqual(second._resolve_id(key[-8:]), key)
        second.append(dict(role='user', content='next'))
        second.close()
        saved = self.session().load(key)
        epochs = saved.data['runtime_epochs']
        self.assertEqual([(e['start'], e['agent_version']) for e in epochs], [(0, '0.6.24'), (2, __version__)])
        self.assertIn('shell_version', epochs[0])
        with patch.object(saved, 'list_saved', return_value=[dict(id=key), dict(id=key[:16] + 'abcd1234')]):
            with self.assertRaises(ValueError):
                saved._resolve_id(key[:15])

    def test_legacy_limits_only_inferred_with_complete_offset_evidence(self):
        messages = []
        for index, extra in enumerate(({}, dict(next_column=1), dict(next_offset=3))):
            key = str(index)
            fn = dict(name='read_file', arguments=json.dumps(dict(path='same', limit=3)))
            result = dict(ok=True, truncated=True, next_offset=4) | extra
            messages.append(dict(role='assistant', tool_calls=[dict(id=key, function=fn)]))
            messages.append(dict(role='tool', tool_call_id=key, content=json.dumps(result)))
        rows = usage.summarize(dict(messages=messages))
        self.assertEqual(rows['paging']['requested_lines'], 1)
        self.assertEqual(rows['paging']['unclassified'], 2)
        self.assertEqual(rows['read_file']['cut'], 2)
        self.assertEqual(rows['version:未知']['calls'], 3)
        self.assertNotIn('cut_reason', messages[1]['content'])

    def test_job_recovery_search_paging_and_version_metrics(self):
        messages = []

        def record(name, result, **args):
            key = str(len(messages))
            fn = dict(name=name, arguments=json.dumps(args))
            messages.append(dict(role='assistant', tool_calls=[dict(id=key, function=fn)]))
            messages.append(dict(role='tool', tool_call_id=key, content=json.dumps(result),
                                 tool_ms=25, started_ms=len(messages) * 100))

        pending = dict(ok=True, complete=False, job_id='j')
        failed = dict(ok=False, complete=True, job_id='j', error_code='COMMAND_FAILED')
        record('run_command', pending)
        record('poll_command', failed)
        record('poll_command', failed)
        record('run_command', dict(pending, job_id='k'))
        record('cancel_command', dict(failed, job_id='k', error_code='COMMAND_CANCELLED'))
        record('poll_command', dict(ok=False, error_code='INVALID_OFFSET'))
        record('run_command', dict(ok=False, steps=[dict(failed, job_id='l'), dict(pending, job_id='m', complete=True)],
                                   error_code='COMMAND_FAILED'))
        record('edit_file', dict(ok=False, error_code='EDIT_CONFLICT'), path='private')
        record('read_file', dict(ok=True, truncated=True, cut_reason='requested_lines'), path='private')
        record('edit_file', dict(ok=True, changed=True), path='private', reuse='token')
        record('web_search', dict(ok=True, provider='google', summary='private', results=[], quality='good',
                                  query_count=4, request_count=1))
        record('web_search', dict(ok=True, provider='google', request_count=9))
        rows = usage.summarize(dict(messages=messages, runtime_epochs=[dict(start=0, agent_version='private'),
                                                                      dict(start=2, agent_version='0.6.25')]))
        jobs = rows['jobs']
        self.assertEqual((jobs['started'], jobs['nonzero'], jobs['cancelled'], jobs['passed']), (4, 2, 1, 1))
        self.assertEqual((jobs['pending'], jobs['repeat_terminal']), (0, 1))
        self.assertEqual(rows['errors'], {'INVALID_OFFSET': 1, 'EDIT_CONFLICT': 1, 'COMMAND_FAILED': 1})
        self.assertEqual(rows['cancel_command']['ok'], 1)
        self.assertEqual(rows['read_file']['cut'], 0)
        self.assertEqual(rows['paging']['requested_lines'], 1)
        self.assertEqual(rows['recovery']['reuse'], 1)
        self.assertEqual(rows['recovery']['rereads'], 1)
        self.assertEqual(rows['recovery']['ms'], 400)
        self.assertEqual(rows['version:未知']['calls'], 1)
        self.assertEqual(rows['version:0.6.25']['errors'], 3)
        self.assertEqual(rows['search:google']['requests'], 1)
        text = '\n'.join(usage.report(rows))
        self.assertNotIn('private', text)
        self.assertIn('请求/检索词 1/4', text)
