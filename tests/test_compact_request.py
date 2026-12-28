"""Exercise the actual wire encoders, with only the HTTP opener replaced."""
import io
import json
from unittest.mock import Mock, patch

from miniagent import images
from miniagent.api import ChatClient
from miniagent.compact_request import text_strategy
from miniagent.config import Config
from miniagent.core import Agent
from tests.compaction_case import CompactionCase
from tests.test_audio import wav
from tests.test_core import call, completion
from tests.test_images import png
from tests.test_protocol_modes import SEARCH, rejected, response, stream


MEMORY = json.dumps(dict(summary='verified', keep=[], compress_users=[], user_states={'active': [1]}))
USAGE = {'prompt_tokens': 200, 'prompt_tokens_details': {'cached_tokens': 150}}


def compact_stream(mode):
    if mode == 'responses':
        item = dict(type='message', role='assistant', phase='final_answer',
                    content=[dict(type='output_text', text=MEMORY)])
        return stream({'type': 'response.output_text.delta', 'delta': MEMORY},
                      {'type': 'response.completed', 'response': dict(status='completed', output=[item], usage=USAGE)})
    delta = {'role': 'assistant', 'content': '[final_answer] ' + MEMORY}
    event = dict(choices=[dict(index=0, delta=delta, finish_reason='stop')], usage=USAGE)
    return io.BytesIO(f'data: {json.dumps(event)}\n\ndata: [DONE]\n\n'.encode())


class CompactRequests(CompactionCase):
    def setUp(self):
        super().setUp()
        self.agent.tools.schemas = SEARCH
        self.agent.tools.execute = Mock()
        self.raw.append(dict(role='user', content='check'))

    def wire(self, mode):
        config = Config(provider='openai', model='gpt-5.4', api_mode=mode, max_retries=2, reasoning_effort='high')
        client = ChatClient(config, 'synthetic')
        self.raw[0]['images'] = images.snapshot(self.session, config, [png()])
        self.session.data.update(status='running', active_turn={'start': 0, 'image_id': 1})
        agent = Agent(client, self.session, self.agent.tools, [{'role': 'system', 'content': 'fixed'}], Mock())
        messages = agent._work_request(agent.request_messages())
        with patch.object(client._opener, 'open', side_effect=[compact_stream(mode), compact_stream(mode)]) as send:
            client.complete(messages, SEARCH)
            self.assertTrue(agent.compact(force=True))
        self.assertEqual(send.call_count, 2)
        work, compact = [json.loads(c.args[0].data) for c in send.call_args_list]
        history = 'input' if mode == 'responses' else 'messages'
        self.assertNotIn('data:image/png', str(compact))
        user = work[history][-1]
        text, image = user['content']
        self.assertIn('data:image/png', str(image))
        user['content'] = text['text']
        self.assertIn('JSON', str(compact[history].pop()))
        self.assertEqual(compact.pop('tool_choice'), 'none')
        work.pop('tool_choice', None)
        limit = 'max_output_tokens' if mode == 'responses' else 'max_completion_tokens'
        self.assertEqual(compact.pop(limit), 5000)
        work.pop(limit)
        self.assertEqual(compact, work)
        self.assertIn('verified', self.session.data['summary'])
        self.assertEqual(len(self.raw), 1)
        report = self.session.data['compact_reports'][-1]
        self.assertEqual(report['diagnostics']['protocol'], 'json')
        row, = report['diagnostics']['requests']
        self.assertEqual(row['cached'], 150)
        self.assertLessEqual(row['first_event_ms'], row['first_output_ms'])
        self.assertNotIn('base64', json.dumps(report))

    def test_chat_prefix(self):
        self.wire('chat')

    def test_responses_prefix(self):
        self.wire('responses')

    def test_compaction_skips_pending_images_and_audio_before_first_work_request(self):
        for mode in ('chat', 'responses'):
            with self.subTest(mode=mode):
                config = Config(provider='openai', model='gpt-6.3-astra', api_mode=mode, max_retries=0)
                client = ChatClient(config, 'synthetic')
                self.raw[0]['images'] = images.snapshot(self.session, config, [wav(), png()])
                self.session.data.update(status='running', active_turn={'start': 0, 'image_id': 1})
                agent = Agent(client, self.session, self.agent.tools, [], Mock())
                agent.vision = 'on'
                with patch.object(client._opener, 'open', side_effect=[compact_stream(mode), compact_stream(mode)]) as send:
                    self.assertTrue(agent.compact(force=True))
                    client.complete(agent._work_request(agent.request_messages()), SEARCH)
                compact, work = [json.loads(c.args[0].data) for c in send.call_args_list]
                self.assertNotIn('data:image/png', str(compact))
                self.assertIn('data:image/png', str(work))
                self.assertNotIn('input_audio', str(compact))
                self.assertIn('input_audio', str(work))

    def test_no_tool_execution_and_both_responses_counted(self):
        self.reply()
        fallback = dict(self.client.complete.return_value, usage=USAGE)
        invalid = dict(completion(MEMORY, [call('bad', name='run_command')]), usage=USAGE)
        self.client.complete.side_effect = [invalid, fallback]
        self.assertTrue(self.agent.compact(force=True))
        first, second = self.client.complete.call_args_list
        self.assertEqual(first.kwargs['tools'], SEARCH)
        self.assertEqual(second.kwargs['tools'][0]['function']['name'], 'compact_context')
        self.agent.tools.execute.assert_not_called()
        self.assertEqual(self.session.data['usage']['compression']['prompt'], 400)
        self.assertIn('known facts', self.session.data['summary'])
        log = self.session.data['compact_reports'][0]['diagnostics']
        self.assertEqual(log['json_fallback'], 'invalid_response')
        self.assertEqual(log['requests'][0]['fallback_count'], 1)
        self.assertEqual([r['kind'] for r in log['requests']], ['compact', 'compact_tool'])

    def test_rejected_choice_never_enables_work_tools(self):
        client = ChatClient(Config(provider='openai', model='test'), 'synthetic')
        self.agent.client = client
        item = dict(type='function_call', name='compact_context', call_id='x', arguments=MEMORY)
        with patch.object(client._opener, 'open', side_effect=[rejected('unsupported tool_choice'), response(item)]) as send:
            self.agent.compact(force=True)
        first, second = [json.loads(c.args[0].data) for c in send.call_args_list]
        self.assertEqual(first['tool_choice'], 'none')
        self.assertEqual([t['name'] for t in second['tools']], ['compact_context'])
        self.assertNotIn('choice', client.disabled)
        self.assertIn('verified', self.session.data['summary'])

    def test_timeout_does_not_resend(self):
        self.agent.client = client = ChatClient(Config(provider='openai', model='test', max_retries=3), 'synthetic')
        with patch.object(client._opener, 'open', side_effect=TimeoutError) as send:
            self.agent.compact(force=True)
        self.assertEqual(send.call_count, 1)
        self.assertTrue(self.session.data['context_failure'])
        self.assertEqual(self.session.data['compact_reports'][0]['diagnostics']['requests'][0]['failed'], 1)

    def test_strict_text_protocol(self):
        for content in ['```json\n' + MEMORY + '\n```', MEMORY + ' other', MEMORY.replace('[]', '{}'),
                        MEMORY[:-1] + ',"keep":[]}', MEMORY[:-1] + ',"tool_calls":[]}',
                        MEMORY.replace('"verified"', 'NaN'), MEMORY.replace('verified', r'\ud800')]:
            with self.subTest(content=content), self.assertRaises(ValueError):
                text_strategy(completion(content))
        for fields in [dict(phase='commentary'), dict(native_search={'actions': [{}]}), dict(refusal='no')]:
            result = completion(MEMORY)
            result['choices'][0]['message'].update(fields)
            with self.assertRaises(ValueError):
                text_strategy(result)
