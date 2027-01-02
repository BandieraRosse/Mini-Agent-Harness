"""Offline coverage for calibration, transport clocks, reporting and recovery."""
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from miniagent import images, performance
from miniagent.api import APIError, ChatClient
from miniagent.budget import PromptCalibration
from miniagent.commands import show_usage
from miniagent.config import Config
from miniagent.session_journal import read_checkpoint
from miniagent.sessions import Session
from tests.compaction_case import CompactionCase
from tests.test_audio import wav
from tests.test_core import call, completion
from tests.test_images import png
from tests.test_protocol_modes import rejected, response, stream


class PerformanceTests(CompactionCase):
    def setUp(self):
        super().setUp()
        self.client.config = Config(provider='openai', model='gpt-6.3-astra')
        self.agent.ui.take_pending_inputs.return_value = []
        self.agent.tools.execute = Mock(return_value={'ok': True})

    def test_mixed_media_expires_then_reuses_text_prefix(self):
        first = dict(completion(None, [call('a')]), usage={'input_tokens': 7000, 'output_tokens': 32})
        second = dict(completion(None, [call('b')]), usage={'input_tokens': 7000, 'output_tokens': 32})
        self.client.complete.side_effect = [first, second, completion(), completion()]
        self.assertTrue(self.agent.run('inspect', attachments=[png(), png(), wav()]))
        self.assertTrue(self.agent.run('next'))
        groups = self.session.data['request_metrics']
        samples = [r for rows in groups.values() for r in rows]
        replay = samples[2]
        self.assertEqual([r['media_tokens'] for r in samples], [522, 0, 0, 0])
        self.assertEqual([r['calibrated'] for r in samples], [0, 0, 1, 1])
        urls = [c.args[0][0].get('input_images', []) for c in self.client.complete.call_args_list]
        self.assertEqual([len(batch) for batch in urls], [3, 0, 0, 0])
        self.assertFalse(any('data:audio/' in url for batch in urls[1:] for url in batch))
        self.assertTrue(7032 <= replay['estimate'] < 7554)
        self.assertIn('prepare_ms', replay)
        self.assertIn('tool_wall_ms', self.session.data['usage'])
        self.assertIn('work_ms', self.session.data['usage'])
        self.assertNotIn('base64', json.dumps(self.session.data))
        self.assertIn('复用实测前缀 0/1', '\n'.join(performance.report(self.session.data)))

    def test_equal_size_image_change_protocol_and_projection_invalidate(self):
        config = self.client.config
        self.session.data.update(status='running', active_turn={'start': 0, 'image_id': 1})
        self.raw.append(dict(role='user', content='inspect', images=images.snapshot(self.session, config, [png()])))
        media = images.budget(self.session)
        messages = self.agent.request_messages()
        calibration = PromptCalibration()
        calibration.observe(messages, [], config, {'input_tokens': 9000}, media_key=media[1])
        restored = PromptCalibration(calibration.measurement)
        size = calibration.measurement['local']
        self.assertEqual(restored.adjust(size, messages, config, [], media=media), 9000)
        self.assertFalse(images.matches_budget(messages, messages, media))
        self.raw[0]['images']['hashes'][0] = 'a' * 64
        changed = images.budget(self.session)
        self.assertNotEqual(changed[1], media[1])
        self.assertEqual(restored.adjust(size, messages, config, [], media=changed), size + 256)
        for other in [replace(config, api_mode='chat'), replace(config, model='test')]:
            self.assertEqual(restored.adjust(size, messages, other, [], media=media), size + 256)
        self.assertEqual(restored.adjust(size, [{'role': 'user', 'content': 'memory'}], config, [], media=media), size + 256)

    def test_network_and_compatibility_retry_without_fake_nonstream_latency(self):
        client = ChatClient(replace(self.client.config, max_retries=1), 'synthetic')
        replies = [rejected('busy', 503), rejected('unsupported reasoning.summary'), response()]
        with patch.object(client._opener, 'open', side_effect=replies), patch('miniagent.transport.time.sleep'):
            performance.complete(self.session, client, 'work', [], stream=False)
        row, = self.session.data['request_metrics']['0']
        self.assertEqual((row['retry_count'], row['fallback_count']), (1, 1))
        self.assertEqual(row['retry_reason'], 'server')
        self.assertNotIn('failure_stage', row)
        self.assertIn('serialize_ms', row)
        self.assertIn('retry_wait_ms', row)
        self.assertGreater(row['sent_bytes'], row['body_bytes'])
        self.assertGreater(row['received_bytes'], 0)
        self.assertNotIn('first_output_ms', row)
        self.assertNotIn('generation_ms', row)
        self.assertNotIn('synthetic', str(row))

    def test_tool_only_stream_and_failed_request_are_journaled(self):
        self.session.append({'role': 'user', 'content': 'inspect'})
        client = ChatClient(self.client.config, 'synthetic')
        item = dict(type='function_call', name='example_tool', call_id='a', arguments='{}')
        events = stream({'type': 'response.created'}, {'type': 'response.output_item.added', 'item': item, 'output_index': 0},
                        {'type': 'response.completed', 'response': dict(status='completed', output=[item])})
        with patch.object(client._opener, 'open', side_effect=[rejected('do not store me', 403), events]):
            with self.assertRaises(APIError):
                performance.complete(self.session, client, 'work', [])
            reply = performance.complete(self.session, client, 'work', [])
        self.session.append(reply['choices'][0]['message'])
        saved = read_checkpoint(self.session.path)
        rows = saved['request_metrics']['1']
        self.assertNotIn('do not store me', str(rows))
        self.assertEqual([r['failed'] for r in rows], [1, 0])
        self.assertEqual([rows[0][k] for k in ('failure_stage', 'failure_category', 'http_status',
                         'retry_eligible', 'received_output')], ['http', 'http', 403, False, False])
        self.assertIn('HTTP 403', '\n'.join(performance.report(saved)))
        row = rows[1]
        self.assertLessEqual(row['first_event_ms'], row['first_output_ms'])
        self.assertEqual(row['request_ms'], row['first_output_ms'] + row['generation_ms'])
        Session._check_usage(saved, saved['messages'])
        row['headers'] = 'invalid'
        with self.assertRaises(ValueError):
            Session._check_usage(saved, saved['messages'])

    def test_failure_stages_are_allowlisted_and_compaction_rows_remain_readable(self):
        client = ChatClient(replace(self.client.config, max_retries=1), 'synthetic')
        report = SimpleNamespace(diagnostics={})
        raw = 'https://example.invalid/private?secret=synthetic'
        partial = stream({'type': 'response.output_text.delta', 'delta': raw},
                         {'type': 'error', 'error': {'code': 'server_error', 'message': raw}})
        partial.status = 200
        with patch.object(client._opener, 'open', side_effect=[TimeoutError(raw), TimeoutError(raw), partial,
                          KeyboardInterrupt(raw)]), patch('miniagent.transport.time.sleep'):
            for kind, failure in [('work', APIError), ('work', APIError), ('compact', KeyboardInterrupt)]:
                with self.assertRaises(failure):
                    performance.complete(self.session, client, kind, [], report=report)
        rows = report.diagnostics['requests']
        self.assertNotIn('synthetic', str(rows))
        self.assertNotIn('example.invalid', str(rows))
        fields = ['failure_stage', 'failure_category', 'http_status', 'received_output', 'stop_reason']
        self.assertEqual([[r[k] for k in fields] for r in rows], [
            ['transport', 'timeout', None, False, 'retry_limit'],
            ['stream', 'server', 200, True, 'partial_output'],
            ['transport', 'cancelled', None, False, 'user_cancelled']])
        self.assertEqual(rows[0]['retry_reason'], 'timeout')
        self.assertTrue(rows[0]['retry_eligible'])
        performance.validate_rows(rows)
        for k, bad in [('stop_reason', raw), ('failure_category', []), ('http_status', True),
                       ('failure_stage', raw), ('retry_reason', raw), ('received_output', 1)]:
            with self.assertRaises(ValueError):
                performance.validate_rows([rows[0] | {k: bad}])
        old = dict(kind='work', failed=1, request_ms=7)
        data = {'compact_reports': [dict(elapsed=1, diagnostics=report.diagnostics)], 'request_metrics': {'0': [old]}}
        text = '\n'.join(performance.report(data))
        self.assertIn('未知 1 次', text)
        self.assertIn('timeout 1 次', text)

    def test_wait_measures_existing_block_without_extra_poll(self):
        manager = self.agent.tools.process_manager = Mock(turn_wait_ms=None)
        manager.wait_for_job.return_value = True
        job = {'job_id': 'job', 'status': 'running'}
        with patch.object(self.agent, '_poll_jobs') as poll, patch('miniagent.performance.monotonic', side_effect=[10, 13]):
            self.assertTrue(self.agent._wait_jobs([job]))
        manager.wait_for_job.assert_called_once_with('job')
        poll.assert_called_once_with([job])
        self.assertEqual(self.session.data['usage']['background_wait_ms'], 3000)
        self.assertEqual(self.session.data['usage']['longest_wait_ms'], 3000)

    def test_command_stages_are_local_and_denial_never_records_launch(self):
        from miniagent.processes import ProcessManager
        manager = ProcessManager(self.session.workspace, lambda *_: False, str)
        self.addCleanup(manager.close)
        with performance.tool_batch(self.session):
            self.assertEqual(manager.run('echo test')['error_code'], 'APPROVAL_DENIED')
        usage = self.session.data['usage']
        self.assertIn('command_check_ms', usage)
        self.assertNotIn('command_launch_ms', usage)
        self.assertIn('创建作业 未知', '\n'.join(performance.report(self.session.data)))
        manager.approve = lambda *_: True
        with performance.tool_batch(self.session):
            result = manager.run('echo test')
        self.assertTrue(result['ok'], result)
        for key in ('command_check_ms', 'command_launch_ms', 'command_wait_ms'):
            self.assertLessEqual(usage[key], usage['tool_wall_ms'] + 1)
            self.assertNotIn(key, result)
        Session._check_usage(self.session.data, self.session.messages)
        usage['command_wait_ms'] = -1
        with self.assertRaises(ValueError):
            Session._check_usage(self.session.data, self.session.messages)

    def test_transport_stage_accumulates_failure_and_omits_old_samples(self):
        with patch.object(performance, 'ms', return_value=25):
            def fail():
                with performance.transport_time('send_ms'):
                    pass
                with performance.transport_time('headers_ms'):
                    raise TimeoutError()
            self.client.complete.side_effect = fail
            with self.assertRaises(TimeoutError):
                performance.complete(self.session, self.client, 'work')
        rows = self.session.data['request_metrics']['0']
        rows.append(dict(kind='work', request_ms=100))
        self.assertEqual(rows[0]['headers_ms'], 25)
        report = '\n'.join(performance.report(self.session.data))
        self.assertIn('等响应头 0.025s · P50 0.025s · P95 0.025s · n=1', report)

    def test_performance_panel_separates_compaction_and_accepts_old_sessions(self):
        data = self.session.data
        data['compact_reports'] = [None, {'elapsed': 1, 'diagnostics': {'requests': 'bad'}}]
        Session._check_usage(data, [])
        self.assertIn('延迟未知', '\n'.join(performance.report(data)))
        data['usage'] = dict(prompt=1200, cached=900, compression=dict(prompt=200, cached=0))
        data['request_metrics'] = {'0': [dict(kind='work', first_output_ms=t, request_ms=t+1, retry_count=0,
                                              retry_wait_ms=0, failed=0, fallback_count=0) for t in (50, 500)]}
        data['compact_reports'].append({'elapsed': 3, 'diagnostics': {}})
        ui = Mock()
        show_usage(SimpleNamespace(ui=ui, session=self.session), 'performance')
        report = ui.print.call_args.args[0]
        for text in ['90.00%', '未缓存 100', '66.67%', '压缩请求未命中缓存', 'P50 0.050s', 'P95 0.500s', '3.000s']:
            self.assertIn(text, report)
        data['usage']['cached_missing'] = True
        self.assertIn('占未缓存输入 未知', '\n'.join(performance.report(data)))
