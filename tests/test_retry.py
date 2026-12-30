"""Offline provider fault injection through the real client, turn and session journal."""
import io
import json
from pathlib import Path
import tempfile
import threading
from unittest.mock import Mock, patch
import urllib.error

from miniagent import goals, performance
from miniagent.api import APIError, ChatClient
from miniagent.config import Config
from miniagent.core import Agent
from miniagent.security import Redactor
from miniagent.sessions import Session, read_checkpoint
from miniagent.ui import Terminal
from tests.api_case import APICase
from tests.storage_case import StorageCase
from tests.test_protocol_modes import rejected, response, stream


BUSY = 'Our servers are currently overloaded. Please try again later.'


def answer(text='done', *, tool=None, phase='final_answer'):
    item = tool or dict(type='message', role='assistant', phase=phase,
                        content=[dict(type='output_text', text=text)])
    return stream({'type': 'response.completed', 'response': {'status': 'completed', 'output': [item]}})


def busy():
    return stream({'type': 'response.created'}, {'type': 'error', 'error': {'message': BUSY}})


def http_error(code, error, delay='0'):
    return urllib.error.HTTPError('https://example.invalid', code, 'mock', {'Retry-After': delay},
                                  io.BytesIO(json.dumps({'error': error}).encode()))


class RecoveryTests(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        redact = Redactor('test-secret')
        self.session = Session(Path(tmp.name), 'openai', 'test', redact=redact)
        self.addCleanup(self.session.close)
        self.ui = Terminal(redact, plain=True)
        self.ui._write = Mock()
        self.client = ChatClient(Config(), 'test-secret')
        self.client.persistent_reconnect = True
        self.client.activity = self.ui.activity
        self.client.notice = self.ui.notice
        self.tools = Mock(schemas=[], completion_blockers=Mock(return_value=[]), spec=['schemas', 'execute', 'completion_blockers'])
        self.tools.execute.return_value = {'ok': True, 'result': 'already saved'}
        self.agent = Agent(self.client, self.session, self.tools, [], self.ui)
        self.agent.max_rounds = 1
        self.waits = []
        self.client._sleep_retry = self.waits.append

    def test_ordinary_work_recovers_after_nine_hours_without_spending_rounds(self):
        failures = [busy() for _ in range(120)]
        with patch.object(self.client._opener, 'open', side_effect=[*failures, answer()]) as send:
            self.assertTrue(self.agent.run('inspect'))
        self.assertGreater(sum(self.waits), 9 * 3600)
        self.assertEqual((len(self.waits), max(self.waits)), (120, 300))
        self.assertEqual(len({call.args[0].data for call in send.call_args_list}), 1)
        data = read_checkpoint(self.session.path)
        self.assertEqual(data['active_turn']['rounds'], 1)
        self.assertNotIn('goal', data)
        row, = data['request_metrics']['1']
        self.assertEqual((row['failed'], row['retry_count'], row['overload_retries']), (0, 120, 120))
        self.assertNotIn(BUSY, str(data))
        self.assertIn('服务过载 120 次', '\n'.join(performance.report(data)))
        performance.validate(data)

    def test_mixed_provider_errors_respect_long_cooldown_and_success_resets_backoff(self):
        failures = [stream({'type': 'error', 'message': BUSY}),
                    stream({'type': 'response.failed', 'response': {'status': 'failed', 'error': {'code': 'server_error'}}}),
                    http_error(429, {'code': 'rate_limit_exceeded'}, '600'),
                    rejected('gateway', 502), rejected('busy', 503), rejected('timeout', 504)]
        with patch.object(self.client._opener, 'open', side_effect=[*failures, answer(), busy(), answer(BUSY)]):
            self.assertTrue(self.agent.run('first'))
            self.assertTrue(self.agent.run('second'))
        self.assertEqual(self.waits, [2, 4, 600, 16, 32, 64, 2])
        self.assertEqual(self.session.messages[-1]['content'], BUSY)  # assistant text is not an error
        row, = self.session.data['request_metrics']['1']
        self.assertEqual((row['server_retries'], row['rate_limit_retries']), (4, 1))

    def test_nonstream_and_bounded_clients_share_classification(self):
        self.client.persistent_reconnect = False
        data = io.BytesIO(json.dumps({'error': {'type': 'overloaded_error'}}).encode())
        with patch.object(self.client._opener, 'open', side_effect=[data, response()]):
            self.client.complete([], stream=False)
        with patch.object(self.client._opener, 'open', side_effect=[busy(), busy(), busy()]) as opened:
            with self.assertRaisesRegex(APIError, 'overloaded'):
                self.client.complete([])
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(self.waits, [.5, .5, 1])

    def test_hard_errors_opt_out_and_unknown_error_do_not_loop(self):
        failures = [rejected(BUSY, 401), rejected(BUSY, 403), rejected(BUSY, 400),
                    http_error(429, {'code': 'insufficient_quota', 'message': 'Too many requests'}),
                    stream({'type': 'error', 'error': {'code': 'invalid_api_key', 'message': BUSY}}),
                    stream({'type': 'error', 'message': 'Unknown error test-secret'}),
                    stream({'type': 'error', 'message': 'context length exceeded'})]
        for failure in failures:
            with patch.object(self.client._opener, 'open', side_effect=[failure]) as opened:
                with self.assertRaises(APIError) as caught:
                    self.client.complete([])
                self.assertNotIn('test-secret', str(caught.exception))
                self.assertEqual(opened.call_count, 1)
        self.client.config = Config(max_retries=0)
        with patch.object(self.client._opener, 'open', side_effect=[busy()]), self.assertRaises(APIError):
            self.client.complete([])
        for ceiling, delay in ((0, 10), (30, 31), (None, 86401)):
            self.client.config = Config(max_retry_after=ceiling)
            with self.subTest(ceiling=ceiling), patch.object(self.client._opener, 'open', side_effect=[
                    http_error(503, {}, str(delay))]), self.assertRaisesRegex(APIError, 'Retry-After'):
                self.client.complete([])
        self.assertFalse(self.waits)

    def test_partial_response_rolls_back_text_summary_and_call_without_replaying_prior_tools(self):
        self.agent.max_rounds = 2
        self.ui.editor = Mock()  # enable real stream and tool previews
        call = dict(type='function_call', name='read_file', call_id='saved', arguments='{}')
        partial = stream({'type': 'response.reasoning_summary_text.delta', 'delta': 'lost summary'},
                         {'type': 'response.output_text.delta', 'delta': 'lost preview'},
                         {'type': 'response.output_item.added', 'output_index': 1,
                          'item': dict(call, call_id='partial', name='write_file')},
                         {'type': 'response.function_call_arguments.delta', 'output_index': 1, 'delta': 'lost argument'})
        with patch.object(self.client._opener, 'open', side_effect=[answer(tool=call), partial, busy(), answer('ready')]) as send:
            self.assertTrue(self.agent.run('inspect'))
        self.tools.execute.assert_called_once()
        self.assertEqual([m['role'] for m in self.session.messages], ['user', 'assistant', 'tool', 'assistant'])
        self.assertEqual(self.session.messages[2]['tool_call_id'], 'saved')
        self.assertEqual(len({c.args[0].data for c in send.call_args_list[1:]}), 1)
        self.assertFalse(self.ui._stream_tools)
        self.assertNotIn('lost', str(self.ui.fragments()) + str(self.session.messages))
        self.assertIn('ready', str(self.ui.fragments()))
        self.assertEqual(self.session.data['request_metrics']['3'][0]['partial_retries'], 1)

    def test_chat_error_at_eof_is_not_mistaken_for_a_retryable_disconnect(self):
        self.client.config = Config(api_mode='chat')
        frame = stream({'type': 'error', 'code': 'invalid_api_key', 'message': 'auth failed'}).getvalue()[:-1]
        with patch.object(self.client._opener, 'open', side_effect=[io.BytesIO(frame)]) as send:
            with self.assertRaisesRegex(APIError, 'auth failed'):
                self.client.complete([])
        self.assertEqual(send.call_count, 1)
        self.assertFalse(self.waits)

    def test_chat_partial_prefix_then_busy_restarts_phase_parser(self):
        self.client.config = Config(api_mode='chat')
        chunk = APICase.stream_chunk
        partial = io.BytesIO(chunk({'content': '[commentary]\nstale'}) + stream({'error': {'message': BUSY}}).getvalue())
        final = io.BytesIO(chunk({'content': '[final_answer]\nnew'}, 'stop') + b'data: [DONE]\n\n')
        with patch.object(self.client._opener, 'open', side_effect=[partial, final]):
            self.assertTrue(self.agent.run('work'))
        self.assertEqual(self.session.messages[-1]['content'], 'new')
        self.assertNotIn('stale', str(self.ui.fragments()))
        self.assertNotIn('[final_answer]', str(self.ui.fragments()))

    def queue_input_on_retry(self):
        pending = []
        self.ui.has_pending_inputs = lambda: bool(pending)
        self.ui.take_ready_pending_inputs = lambda: [pending.pop()] if pending else []
        self.client._sleep_retry = lambda delay: pending.append('changed scope')

    def test_new_input_replaces_only_unsent_retry_without_using_another_round(self):
        self.queue_input_on_retry()
        with patch.object(self.client._opener, 'open', side_effect=[busy(), answer()]) as opened:
            self.assertTrue(self.agent.run('start'))
        self.assertIn('changed scope', opened.call_args.args[0].data.decode())
        self.assertEqual([m['content'] for m in self.session.messages], ['start', 'changed scope', 'done'])
        self.assertEqual(self.session.data['active_turn']['rounds'], 1)

    def test_input_during_backoff_resets_progress_guard_and_prepare_timer(self):
        self.agent.max_rounds = 4
        self.queue_input_on_retry()
        now = [0.0]
        enqueue = self.client._sleep_retry
        def wait(delay):
            now[0] += delay
            enqueue(delay)
        self.client._sleep_retry = wait
        notes = [answer('checking', phase='commentary') for _ in range(3)]
        with patch('miniagent.core.time') as clock, patch('miniagent.performance.monotonic', lambda: now[0]), \
                patch.object(self.client._opener, 'open', side_effect=[*notes[:2], busy(), notes[2], answer()]):
            clock.monotonic.side_effect = lambda: now[0]
            self.assertTrue(self.agent.run('work'))
        index = next(i for i, msg in enumerate(self.session.messages) if msg['content'] == 'changed scope')
        self.assertEqual(self.session.data['request_metrics'][str(index + 1)][0]['prepare_ms'], 0)

    def test_input_during_review_retry_discards_stale_draft_and_rechecks(self):
        self.agent.max_rounds = 2
        self.queue_input_on_retry()
        verdict = answer('{"status":"complete","reason":"verified"}')
        with patch.object(self.client._opener, 'open', side_effect=[answer('old draft'), busy(), answer('new'), verdict]) as send:
            self.assertTrue(goals.pursue(self.agent, 'inspect'))
        self.assertIn('changed scope', send.call_args_list[2].args[0].data.decode())
        self.assertEqual(self.session.data['goal']['reviews'], 1)
        self.assertEqual(self.session.messages[-1]['content'], 'new')
        self.assertNotIn('old draft', str(self.ui.fragments()))

    def test_time_is_review_evidence_not_a_deadline_even_after_long_service_wait(self):
        self.agent.max_rounds = 2
        responses = [http_error(429, {}, '36000'), answer('draft'), answer('{"status":"continue","reason":"check"}'),
                     answer('finished'), answer('{"status":"complete","reason":"verified"}')]
        with patch('miniagent.goals.monotonic', lambda: sum(self.waits)), \
                patch.object(self.client._opener, 'open', side_effect=responses) as send:
            self.assertTrue(goals.pursue(self.agent, '用 9 小时完成'))
        self.assertEqual(goals.progress(self.session), ('complete', 36000, '用 9 小时完成'))
        self.assertIn('36000s', send.call_args_list[2].args[0].data.decode())
        self.assertNotIn('36000s', str(self.session.messages))

    def test_goal_retries_only_the_private_review_including_partial_output(self):
        verdict = answer('{"status":"complete","reason":"verified"}')
        partial = stream({'type': 'response.output_text.delta', 'delta': 'uncommitted'})
        with patch.object(self.client._opener, 'open', side_effect=[answer('ready'), busy(), partial, verdict]) as opened:
            self.assertTrue(goals.pursue(self.agent, 'verify'))
        self.assertEqual(len({c.args[0].data for c in opened.call_args_list[1:]}), 1)
        work, review = self.session.data['request_metrics']['1']
        self.assertEqual((work['retry_count'], review['retry_count']), (0, 2))
        self.assertEqual(self.session.data['goal']['reviews'], 1)
        self.assertEqual(len(self.session.messages), 2)
        self.assertNotIn('uncommitted', str(self.session.messages))

    def test_compaction_uses_same_transport_without_dispatching_partial_calls(self):
        partial = stream({'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'reasoning'}})
        with patch.object(self.client._opener, 'open', side_effect=[busy(), partial, answer('summary')]):
            result = self.client.complete([], tools=[], compaction_limit=512)
        self.assertEqual(result['choices'][0]['message']['content'], 'summary')
        self.assertEqual(self.waits, [2, 4])

    def test_cancel_during_service_wait_never_resends_or_completes(self):
        event = self.client.cancel_event = threading.Event()
        def cancel(delay):
            self.assertIn('服务过载', self.ui.activity.label())
            event.set()
        self.client._sleep_retry = cancel
        with patch.object(self.client._opener, 'open', side_effect=[busy()]) as send, self.assertRaises(KeyboardInterrupt):
            goals.pursue(self.agent, 'inspect')
        self.assertEqual(send.call_count, 1)
        self.assertEqual(self.session.data['goal']['status'], 'paused')
        self.assertEqual(len(self.session.messages), 1)
