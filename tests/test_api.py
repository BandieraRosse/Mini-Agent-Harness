import ssl
import errno
import io
import json
import socket
import tempfile
import threading
from types import SimpleNamespace
import urllib.error
import urllib.response
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from miniagent.api import APIError, ChatClient, _events
from miniagent.config import Config
from miniagent.context import fixed_messages


DEEPSEEK_CHAT_URL = "https://api.deepseek.com/chat/completions"


class APITests(unittest.TestCase):
    def test_large_output_limits_on_all_protocols(self):
        for config, key in ((Config(), "max_output_tokens"),
                            (Config(model="deepseek-chat", api_mode="chat"), "max_tokens"),
                            (Config(provider="openai", api_mode="chat", max_tokens=65536), "max_completion_tokens")):
            payload = ChatClient(config, "test")._payload([{"role": "user", "content": "work"}], [], True)
            self.assertEqual(payload[key], config.max_tokens)
            self.assertGreaterEqual(config.max_tokens, 32768)

    def test_responses_ordered_preview_and_authoritative_completion(self):
        client = ChatClient(Config(max_retries=0), "test-token")
        events = [
            {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "one"},
            {"type": "response.output_text.done", "output_index": 1, "content_index": 0, "text": "one"},
            {"type": "response.output_text.delta", "output_index": 1, "content_index": 1, "delta": "two"},
            {"type": "response.output_text.done", "output_index": 2, "text": "three"},
            {"type": "response.output_text.delta", "output_index": 1, "delta": "late"},
            {"type": "response.completed", "response": {"status": "completed", "output": [
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
                for text in ["updated", "three"]]}}]
        def request():
            data = "".join(f"data: {json.dumps(item)}\n\n" for item in events).encode()
            with patch.object(client._opener, "open", return_value=io.BytesIO(data)):
                return client.complete([], on_text=parts.append)
        parts = []
        message = request()["choices"][0]["message"]
        self.assertEqual("".join(parts), "onetwo\n\nthree")
        self.assertEqual(message["content"], "updated\n\nthree")
        for index in (-1, False, "1"):
            events[0]["content_index"] = index
            with self.assertRaises(APIError):
                request()

    def test_deepseek_activity_stops_at_text_or_tool_without_exposing_reasoning(self):
        for model in ("deepseek-flash", "deepseek-v4-pro"):
            for signal in ({"type": "response.output_text.delta", "delta": "answer"},
                           {"type": "response.output_item.added", "output_index": 1,
                            "item": {"type": "function_call", "name": "read_file"}}):
                client = ChatClient(Config(model=model, max_retries=0), "test-token")
                events = [
                    {"type": "response.output_item.added", "item": {"type": "reasoning"}},
                    {"type": "response.reasoning_text.delta", "delta": "private"},
                    signal,
                    {"type": "response.completed", "response": {"status": "completed",
                     "output": [{"type": "message", "role": "assistant",
                                 "content": [{"type": "output_text", "text": "answer"}]}]}}]
                data = "".join(f"data: {json.dumps(item)}\n\n" for item in events).encode()
                states, public = [], []
                with patch.object(client._opener, "open", return_value=io.BytesIO(data)):
                    client.complete([], on_thinking=states.append, on_summary=public.append,
                                    on_text=lambda part: states.append(part), on_tool=lambda tool: states.append("tool"))
                self.assertEqual(states, [True, False, signal.get("delta", "tool")])
                self.assertEqual(public, [])

    def test_thinking_has_a_separate_stream_on_all_sources(self):
        for config in (Config(), Config(model="deepseek-v4-pro"),
                       Config(base_url=DEEPSEEK_CHAT_URL), Config(base_url="https://example.org"),
                       Config(provider="openai", base_url="https://example.org/responses")):
            with self.subTest(endpoint=config.endpoint):
                client = ChatClient(config, "test-token")
                if config.uses_responses:
                    events = [{"type": "response.reasoning_text.delta", "delta": "step"},
                              {"type": "response.reasoning_text.done", "text": "step"},
                              {"type": "response.completed", "response": {"status": "completed", "output": [
                                  {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "step"}]},
                                  {"type": "message", "role": "assistant",
                                   "content": [{"type": "output_text", "text": "answer"}]}]}}]
                    raw = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
                else:
                    raw = (self.stream_chunk({"reasoning_content": "step"})
                           + self.stream_chunk({"content": "answer"}, "stop") + b"data: [DONE]\n\n")
                reasoning, summaries = [], []
                with patch.object(client._opener, "open", return_value=io.BytesIO(raw)):
                    client.complete([], on_reasoning=reasoning.append, on_summary=summaries.append)
                self.assertEqual(reasoning, ["step"])
                self.assertFalse(summaries)

    def test_model_requests_ignore_environment_and_system_proxies(self):
        proxies = {'http': 'http://proxy.invalid:7890', 'https': 'http://proxy.invalid:7890'}
        for provider in ('deepseek', 'openai'):
            for base_url in ('http://localhost:8000/v1', 'https://api.example.test/v1'):
                for operation in ('stream', 'json', 'models'):
                    with self.subTest(provider=provider, base_url=base_url, operation=operation):
                        config = Config(provider=provider, base_url=base_url, max_retries=0)
                        targets = []

                        def respond(handler, factory, request, **kwargs):
                            targets.append(request.host)
                            self.assertFalse(request.has_proxy())
                            self.assertIsNone(request._tunnel_host)
                            if operation == 'models':
                                raw = json.dumps({'data': [{'id': 'test-model'}]}).encode()
                            elif operation == 'json':
                                raw = json.dumps({'choices': [{'message': {
                                    'role': 'assistant', 'content': '[final_answer]\nReady'},
                                    'finish_reason': 'stop'}]}).encode()
                            else:
                                raw = self.stream_chunk({'content': '[final_answer]\nReady'}, 'stop') + b'data: [DONE]\n\n'
                            response = urllib.response.addinfourl(io.BytesIO(raw), {}, request.full_url, 200)
                            response.msg = 'OK'
                            return response

                        with patch('urllib.request.getproxies', return_value=proxies) as discover, patch(
                                'urllib.request.proxy_bypass', return_value=False), patch(
                                'urllib.request.AbstractHTTPHandler.do_open', autospec=True, side_effect=respond):
                            client = ChatClient(config, 'secret-token')
                            if operation == 'models':
                                self.assertEqual(client.list_models(), ['test-model'])
                            else:
                                self.assertEqual(client.complete([], stream=operation == 'stream')[
                                    'choices'][0]['message']['phase'], 'final_answer')
                            discover.assert_not_called()
                        self.assertEqual(targets, ['localhost:8000' if base_url.startswith('http:') else 'api.example.test'])

    @staticmethod
    def stream_chunk(delta, finish=None, **choice_fields):
        return ('data: ' + json.dumps({'choices': [{
            'index': 0, 'delta': delta, 'finish_reason': finish, **choice_fields,
        }]}) + '\n\n').encode()

    def test_live_progress_counts_sse_bytes_and_only_semantic_deltas(self):
        from miniagent.activity import Activity
        from miniagent.budget import estimate_tokens
        parts = ['a', 'bc', '中', '😀']
        chat = b''.join(self.stream_chunk({'content': part}) for part in parts)
        chat += self.stream_chunk({}, 'stop') + b'data: [DONE]\n\n'
        events = [dict(type='response.output_text.delta', delta=p) for p in parts]
        events.append(dict(type='response.output_text.done', text=''.join(parts)))
        events.append(dict(type='response.completed', response={'status': 'completed', 'output': [
            {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': ''.join(parts)}]}]}))
        responses = ''.join(f'data: {json.dumps(e, ensure_ascii=False)}\n\n' for e in events).encode()
        for mode, data in [('chat', chat), ('responses', responses)]:
            client = ChatClient(Config(provider='openai', api_mode=mode, max_retries=0), 'fake')
            client.activity = Activity()
            traffic = []
            client.record_traffic = lambda up, down: traffic.append((up, down))
            with patch.object(client._opener, 'open', return_value=io.BytesIO(data)) as opened:
                client.complete([])
            sent = len(opened.call_args.args[0].data)
            self.assertEqual(traffic, [(sent, len(data))])
            self.assertEqual(client.activity.sent, sent)
            self.assertIn('↑ ', client.activity.label())
            self.assertEqual(client.activity.received, len(data))
            self.assertIn(f'≈{estimate_tokens("".join(parts))} tokens', client.activity.label())
            client.activity.retry(1, 2, 3)
            self.assertIn('1/2', client.activity.label())
            client.activity.attempt()
            self.assertEqual(client.activity.sent, 0)
            self.assertEqual((client.activity.received, client.activity.units), (0, 0))

    def test_traffic_json_and_rejected_attempt_without_activity(self):
        client = ChatClient(Config(api_mode="chat", max_retries=1), "fake")
        traffic = []
        client.record_traffic = lambda up, down: traffic.append((up, down))
        error = urllib.error.HTTPError(client.config.endpoint, 503, "busy", Message(), io.BytesIO(b"busy"))
        raw = b'{"choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}'
        with patch.object(client._opener, "open", side_effect=[error, io.BytesIO(raw)]) as opened, \
                patch("miniagent.transport.time.sleep"):
            client.complete([], stream=False)
        sent = len(opened.call_args.args[0].data)
        self.assertEqual(traffic, [(sent, 4), (sent, len(raw))])

    def test_chat_empty_trailers_preserve_text_and_usage(self):
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=0), 'secret-token')
        finish = self.stream_chunk({'content': 'hello'}, 'stop', native_finish_reason='stop')
        nulls = dict(role=None, content=None, reasoning_content=None, tool_calls=None)
        for trailer in (self.stream_chunk(nulls, native_finish_reason=None), self.stream_chunk({}),
                        self.stream_chunk({'content': None}, logprobs=None),
                        self.stream_chunk(dict(content='', reasoning_summary='', refusal=None)),
                        self.stream_chunk({}, 'stop', native_finish_reason='stop')):
            for before in (True, False):
                usage = b'data: {"choices":[],"usage":{"total_tokens":25}}\n\n'
                raw = finish + (usage + trailer if before else trailer + usage) + b'data: [DONE]\n\n'
                with self.subTest(trailer=trailer, before=before), patch.object(
                        client._opener, 'open', return_value=io.BytesIO(raw)):
                    text = []
                    result = client.complete([], on_text=text.append)
                    self.assertEqual(text, ['hello'])
                    self.assertEqual(result['choices'][0]['message']['content'], 'hello')
                    self.assertEqual(result['usage']['total_tokens'], 25)

    def test_chat_duplicate_finish_with_usage_and_tool_validation(self):
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=0), 'secret-token')
        call = {'index': 0, 'id': 'one', 'type': 'function', 'function': {'name': 'example', 'arguments': '{}'}}
        trailer = (b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],'
                   b'"usage":{"total_tokens":25}}\n\ndata: [DONE]\n\n')
        for calls in ([call], [dict(call, id='')], [call, dict(call, index=1)]):
            raw = self.stream_chunk({'tool_calls': calls}, 'tool_calls') + trailer
            with self.subTest(calls=calls), patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
                if calls == [call]:
                    result = client.complete([])
                    self.assertEqual(result['usage']['total_tokens'], 25)
                    self.assertEqual(len(result['choices'][0]['message']['tool_calls']), 1)
                else:
                    with self.assertRaisesRegex(APIError, 'incomplete or duplicate'):
                        client.complete([])

    def test_chat_trailers_fail_closed(self):
        client = ChatClient(Config(provider='openai', api_mode='chat'), 'secret-token')
        finish = self.stream_chunk({'content': 'private'}, 'stop', native_finish_reason='stop')
        chunk = self.stream_chunk
        bad = [chunk({key: 'private'}) for key in (
            'content', 'reasoning_content', 'reasoning_summary', 'refusal', 'thought_signature', 'role')]
        bad.extend([chunk({'tool_calls': [{'index': 0}]}), chunk({'tool_calls': []}),
                    chunk({}, 'tool_calls'), chunk({}, ''), chunk({}, native_finish_reason='other'),
                    chunk({}, extra=None), chunk({}, logprobs={}), chunk(None), chunk({}, index=1),
                    b'data: {"error":{"message":"gateway"}}\n\n'])
        for tail in [item + b'data: [DONE]\n\n' for item in bad] + [chunk({})]:
            with self.subTest(tail=tail), patch.object(client._opener, 'open',
                    return_value=io.BytesIO(finish + tail)) as opened:
                with self.assertRaises(APIError):
                    client.complete([])
                opened.assert_called_once()

    def test_chat_phase_diagnostic_reports_wire_locations_without_using_ignored_fields(self):
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=0), 'secret-token')
        text = 'Private body with an inline [final_answer] marker'
        raw = self.stream_chunk({'content': text, 'end_turn': 'private-value'}, 'stop',
                                phase='final_answer') + b'data: [DONE]\n\n'
        for enabled in (False, True):
            with self.subTest(enabled=enabled), patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
                result = client.complete([], phase_diagnostics=enabled)
                self.assertNotIn('phase', result['choices'][0]['message'])
                if enabled:
                    self.assertEqual(result['phase_diagnostic'], {
                        'transport': 'chat/sse', 'finish_reason': 'stop',
                        'fields': ['choice.phase', 'delta.end_turn'],
                        'body_marker': True, 'body_marker_used': False,
                    })
                else:
                    self.assertNotIn('phase_diagnostic', result)

    def test_chat_json_phase_diagnostic_distinguishes_marker_from_raw_metadata(self):
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=0), 'secret-token')
        raw = json.dumps({'choices': [{'message': {'role': 'assistant',
            'content': '[final_answer]\nPrivate body', 'end_turn': 'private-value'},
            'finish_reason': 'stop'}]}).encode()
        with patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
            result = client.complete([], stream=False, phase_diagnostics=True)
        self.assertEqual(result['choices'][0]['message']['phase'], 'final_answer')
        self.assertEqual(result['phase_diagnostic'], {
            'transport': 'chat/json', 'finish_reason': 'stop', 'fields': ['message.end_turn'],
            'body_marker': True, 'body_marker_used': True,
        })

    def test_responses_end_turn_controls_phase_and_rejects_conflicts(self):
        item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
        result = {"status": "completed", "output": [item]}
        for end_turn, phase in ((True, "final_answer"), (False, "commentary")):
            reply = ChatClient._responses_completion(dict(result, end_turn=end_turn))
            self.assertEqual(reply["choices"][0]["message"]["phase"], phase)
        with self.assertRaises(APIError):
            ChatClient._responses_completion(dict(result, end_turn="true"))
        item["phase"] = "final_answer"
        with self.assertRaises(APIError):
            ChatClient._responses_completion(dict(result, end_turn=False))

    def test_responses_without_phase_preserves_literal_chat_markers(self):
        body = "[commentary]\nExample:\n[final_answer]\nHello"
        item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": body}]}
        result = ChatClient._responses_completion({"status": "completed", "output": [item]})
        message = result["choices"][0]["message"]
        self.assertNotIn("phase", message)
        self.assertEqual(message["content"], body)

    def test_responses_phase_diagnostic_distinguishes_event_from_terminal_item(self):
        client = ChatClient(Config(provider='deepseek', model='deepseek-flash', max_retries=0), 'secret-token')
        item = {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Private body'}]}
        terminal = {'status': 'completed', 'output': [item]}
        events = [{'type': 'response.output_item.done', 'item': {**item, 'phase': 'final_answer'}},
                  {'type': 'response.completed', 'response': terminal}]
        raw = ''.join('data: ' + json.dumps(event) + '\n\n' for event in events).encode()
        with patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
            result = client.complete([], phase_diagnostics=True)
        self.assertNotIn('phase', result['choices'][0]['message'])
        self.assertEqual(result['phase_diagnostic'], {
            'transport': 'responses/sse', 'finish_reason': 'stop', 'fields': ['event.item.phase'],
            'body_marker': False, 'body_marker_used': False,
        })

        item['phase'] = 'final_answer'
        with patch.object(client._opener, 'open', return_value=io.BytesIO(json.dumps(terminal).encode())):
            result = client.complete([], stream=False, phase_diagnostics=True)
        self.assertEqual(result['choices'][0]['message']['phase'], 'final_answer')
        self.assertEqual(result['phase_diagnostic']['fields'], ['output[*].phase'])
        self.assertEqual(result['phase_diagnostic']['transport'], 'responses/json')

    def test_terminal_marker_at_eof_without_blank_line(self):
        for ending in (b'data: [DONE]', b'data: [DONE]\n', b'data: [DONE]\r\n'):
            with self.subTest(ending=ending):
                self.assertEqual(list(_events(io.BytesIO(ending))), ['[DONE]'])
        with self.assertRaises(APIError):
            list(_events(io.BytesIO(b'data: [DON')))

    def test_stream_eof_diagnostics_never_accept_partial_tools_or_leak_arguments(self):
        client = ChatClient(Config(base_url=DEEPSEEK_CHAT_URL, max_retries=0), 'secret-token')
        call = {'index': 0, 'id': 'call-1', 'type': 'function',
                'function': {'name': 'run_command', 'arguments': '{"command":"private-command"}'}}
        for finish in (None, 'tool_calls'):
            with self.subTest(finish=finish):
                raw = self.stream_chunk({'tool_calls': [call]}, finish)
                with patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
                    with self.assertRaises(APIError) as caught:
                        client.complete([])
                message = str(caught.exception)
                self.assertIn('SSE events=1', message)
                self.assertIn('tool calls=1, generated=yes', message)
                self.assertIn('finish_reason=' + (finish or 'missing/unknown'), message)
                self.assertNotIn('private-command', message)
                self.assertNotIn('secret-token', message)

    def test_tool_stream_callback_receives_assembled_display_snapshot(self):
        client = ChatClient(Config(base_url=DEEPSEEK_CHAT_URL, max_retries=0), 'secret-token')
        raw = (self.stream_chunk({'tool_calls': [{
                   'index': 0, 'id': 'call-1', 'type': 'function',
                   'function': {'name': 'run_command', 'arguments': '{"command":"echo '}}]})
               + self.stream_chunk({'tool_calls': [{
                   'index': 0, 'function': {'arguments': 'hello"}'}}]})
               + self.stream_chunk({}, 'tool_calls') + b'data: [DONE]\n\n')
        updates = []
        with patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
            result = client.complete([], on_tool=updates.append)
        self.assertEqual(updates, [
            {'index': 0, 'id': 'call-1', 'name': 'run_command',
             'arguments': '{"command":"echo '},
            {'index': 0, 'id': 'call-1', 'name': 'run_command',
             'arguments': '{"command":"echo hello"}'},
        ])
        self.assertEqual(result['choices'][0]['message']['tool_calls'][0]['function']['arguments'],
                         '{"command":"echo hello"}')

    def test_gateway_finish_reasons_gate_tool_calls_and_text(self):
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=0), 'secret-token')
        call = {'id': 'call-1', 'type': 'function',
                'function': {'name': 'read_file', 'arguments': '{"path":"example.txt"}'}}
        for finish, native, error in (
            ('tool_calls', 'max_tokens', 'reached its token limit'),
            ('tool_calls', 'MALFORMED_FUNCTION_CALL', 'did not finish successfully'),
            ('stop', 'safety', 'did not finish successfully'),
            ('max_tokens', None, 'reached its token limit'),
            ('tool_calls', 'stop', None),
            ('tool_calls', None, None),
        ):
            for stream in (True, False):
                with self.subTest(finish=finish, native=native, stream=stream):
                    metadata = {} if native is None else {'native_finish_reason': native}
                    if finish == 'tool_calls':
                        delta = {'tool_calls': [dict(call, index=0) if stream else call]}
                    else:
                        delta = {'content': '[final_answer]\nReady'}
                    if stream:
                        raw = (self.stream_chunk(delta) + self.stream_chunk({}, finish, **metadata)
                               + b'data: [DONE]\n\n')
                    else:
                        choice = {'finish_reason': finish, 'message': {'role': 'assistant', **delta}, **metadata}
                        raw = json.dumps({'choices': [choice]}).encode()
                    with patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
                        if error:
                            with self.assertRaisesRegex(APIError, error):
                                client.complete([], stream=stream)
                        else:
                            message = client.complete([], stream=stream)['choices'][0]['message']
                            self.assertEqual(message['tool_calls'], [call])

    def test_unterminated_gateway_error_is_reported_instead_of_generic_eof(self):
        client = ChatClient(Config(base_url=DEEPSEEK_CHAT_URL, max_retries=0), 'secret-token')
        raw = b'data: {"error":{"message":"upstream disconnected secret-token"}}\n'
        with patch.object(client._opener, 'open', return_value=io.BytesIO(raw)):
            with self.assertRaises(APIError) as caught:
                client.complete([])
        self.assertIn('upstream disconnected [REDACTED]', str(caught.exception))
        self.assertNotIn('secret-token', str(caught.exception))

    def test_eof_retries_only_before_generated_output(self):
        valid = self.stream_chunk({'content': '[commentary]\nReady'}, 'stop') + b'data: [DONE]\n\n'
        for first, expected_requests in ((b': keep-alive\n\n', 2),
                                        (self.stream_chunk({'content': 'partial'}), 1)):
            with self.subTest(expected_requests=expected_requests):
                client = ChatClient(Config(base_url=DEEPSEEK_CHAT_URL, max_retries=1), 'secret-token')
                with patch.object(client._opener, 'open', side_effect=[io.BytesIO(first), io.BytesIO(valid)]) as opener, patch('miniagent.transport.time.sleep'):
                    if expected_requests == 2:
                        self.assertEqual(client.complete([])['choices'][0]['message']['phase'], 'commentary')
                    else:
                        with self.assertRaises(APIError):
                            client.complete([])
                    self.assertEqual(opener.call_count, expected_requests)

    def test_retry_after_respects_server_delay_and_bounds_wait(self):
        client = ChatClient(Config(max_retries=1), 'secret-token')
        for code, value, delay in [(429, '3', 3), (503, 'Thu, 01 Jan 1970 00:00:09 GMT', 9),
                                   (429, 'bad', .5), (503, '180', 180), (503, '181', None)]:
            with self.subTest(value=value):
                headers = Message()
                headers['Retry-After'] = value
                error = urllib.error.HTTPError(client.config.endpoint, code, 'busy', headers, io.BytesIO())
                with patch.object(client._opener, 'open', side_effect=[error, TimeoutError()]) as opener, \
                        patch('miniagent.transport.time.time', return_value=0), patch('miniagent.transport.time.sleep') as sleep:
                    with self.assertRaises(APIError) as caught:
                        client.complete([])
                if delay is None:
                    sleep.assert_not_called()
                    self.assertEqual(opener.call_count, 1)
                    self.assertIn('Retry-After 181s 超过上限 180s', str(caught.exception))
                else:
                    sleep.assert_called_once_with(delay)
                    self.assertEqual(opener.call_count, 2)

    def test_gateway_cooldown_can_be_cancelled_without_resending(self):
        from miniagent.activity import Activity
        client = ChatClient(Config(), 'fake')
        client.activity = Activity()
        client.cancel_event = threading.Event()
        headers = Message()
        headers['Retry-After'] = '87'
        errors = [urllib.error.HTTPError(client.config.endpoint, code, 'busy', headers, io.BytesIO())
                  for code in (500, 503)]
        def wait(delay):
            if delay == 87:
                self.assertIn('HTTP 503 · 2/2', client.activity.label())
                self.assertIn('Esc', client.activity.label())
                client.cancel_event.set()
        with patch.object(client._opener, 'open', side_effect=errors) as opener, \
                patch.object(client.cancel_event, 'wait', side_effect=wait), self.assertRaises(KeyboardInterrupt):
            client.complete([])
        self.assertEqual(opener.call_count, 2)

    def test_responses_eof_retries_only_before_output(self):
        client = ChatClient(Config(max_retries=1), 'secret-token')
        for kind in ('response.created', 'response.function_call_arguments.done',
                     'response.reasoning_text.delta', 'response.output_text.delta'):
            with self.subTest(kind=kind):
                data = ('data: ' + json.dumps({'type': kind, 'delta': 'x'}) + '\n\n').encode()
                with patch.object(client._opener, 'open', side_effect=[io.BytesIO(data), io.BytesIO()]) as opener, \
                        patch('miniagent.transport.time.sleep'):
                    with self.assertRaisesRegex(APIError, 'terminal event'):
                        client.complete([])
                self.assertEqual(opener.call_count, 2 if kind == 'response.created' else 1)

    def test_deepseek_responses_stream_replays_reasoning_phase_and_tool_pair(self):
        client = ChatClient(Config(max_retries=0), "secret-token")
        reasoning = {"type": "reasoning", "content": [
            {"type": "reasoning_text", "text": "Need to inspect. "},
            {"type": "reasoning_text", "text": "Check the workspace."},
        ]}
        commentary = {"type": "message", "role": "assistant", "phase": "commentary",
                      "content": [{"type": "output_text", "text": "Checking."}]}
        call = {"type": "function_call", "id": "item-1", "call_id": "call-1",
                "name": "list_directory", "arguments": '{"path":"."}'}
        final = {**commentary, "phase": "final_answer",
                 "content": [{"type": "output_text", "text": "[commentary] is the literal text."}]}

        def event(kind, **fields):
            return ("data: " + json.dumps({"type": kind, **fields}) + "\n\n").encode()

        usage = {"input_tokens": 10, "output_tokens": 2}
        first = event("response.completed", response={"status": "completed", "output": [reasoning, commentary, call]})
        second = (event("response.output_text.delta", delta=final["content"][0]["text"])
                  + event("response.completed", response={"status": "completed", "output": [final], "usage": usage}).rstrip())
        user = {"role": "user", "content": "Check the project."}
        tools = [{"type": "function", "function": {"name": "list_directory", "parameters": {"type": "object"}}}]
        output = {"role": "tool", "tool_call_id": "call-1", "content": "README.md"}
        with patch.object(client._opener, "open", side_effect=[io.BytesIO(first), io.BytesIO(second)]) as opener:
            choice = client.complete([user], tools)["choices"][0]
            self.assertEqual(choice["finish_reason"], "tool_calls")
            self.assertEqual(choice["message"]["phase"], "commentary")
            fragments = []
            result = client.complete([user, choice["message"], output], tools, fragments.append)
        self.assertEqual(result["usage"], usage)
        message = result["choices"][0]["message"]
        self.assertEqual(message["phase"], "final_answer")
        self.assertEqual(message["content"], "".join(fragments))
        request = opener.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/responses")
        body = json.loads(request.data)
        self.assertEqual(body["tools"], [{"type": "function", "strict": False, **tools[0]["function"]}])
        self.assertEqual(body["input"][1:], [reasoning, commentary,
                         {key: value for key, value in call.items() if key != "id"},
                         {"type": "function_call_output", "call_id": "call-1", "output": "README.md"}])

    def test_responses_public_summary_and_streamed_tool_arguments(self):
        client = ChatClient(Config(max_retries=0), "test-token")
        call = {"type": "function_call", "call_id": "c", "name": "read_file", "arguments": ""}
        summary = {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Inspecting."}]}
        events = [
            {"type": "response.reasoning_text.delta", "delta": "private"},
            {"type": "response.reasoning_summary_text.delta", "delta": "Inspect"},
            {"type": "response.reasoning_summary_text.done", "text": "Inspecting."},
            {"type": "response.output_item.added", "output_index": 2, "item": call},
            {"type": "response.function_call_arguments.delta", "output_index": 2, "delta": "{}"},
            {"type": "response.completed", "response": {"status": "completed",
             "output": [summary, {**call, "arguments": "{}"}]}},
        ]
        for chunks in (events, events[-1:]):
            stream = "".join(f"data: {json.dumps(event)}\n\n" for event in chunks).encode()
            parts, previews = [], []
            with patch.object(client._opener, "open", return_value=io.BytesIO(stream)):
                message = client.complete([], on_tool=previews.append,
                                          on_summary=parts.append)["choices"][0]["message"]
            self.assertEqual("".join(parts), "Inspecting." if chunks == events else "")
            self.assertEqual(message["reasoning_summary"], "Inspecting.")
            self.assertEqual(previews[-1]["arguments"], "{}")
            self.assertEqual(len(previews), 2 if chunks == events else 1)

    def test_prompt_locates_workspace_storage_without_creating_it(self):
        from miniagent.storage import workspace_root

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch.dict("os.environ", MINIAGENT_HOME=str(root / "state")), \
                    patch("miniagent.context.user_directory", return_value=root / "profile"):
                prompt = fixed_messages(root)[0]["content"]
                self.assertIn(str(workspace_root(root)), prompt)
                self.assertIn(str(root / "profile" / "config.json"), prompt)
                self.assertIn("sessions/", prompt)
                self.assertIn(".jsonl", prompt)
                self.assertIn("logs/compact.log", prompt)
                self.assertFalse((root / "state").exists())

    def test_fixed_messages_loads_global_override_and_local_instructions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            profile = root / "profile"
            workspace = root / "workspace"
            profile.mkdir()
            workspace.mkdir()
            (profile / "AGENTS.md").write_text("global rule", encoding="utf-8")
            (workspace / "AGENTS.md").write_text("project rule", encoding="utf-8")
            (workspace / "AGENTS.local.md").write_text("local paths", encoding="utf-8")
            with patch("miniagent.context.user_directory", return_value=profile):
                messages = fixed_messages(workspace)
            self.assertEqual([item["content"] for item in messages[1:]], [
                "Global instructions (AGENTS.md):\nglobal rule",
                "Project instructions (AGENTS.md):\nproject rule",
                "Project local instructions (AGENTS.local.md):\nlocal paths",
            ])

            (workspace / "AGENTS.override.md").write_text("override rule", encoding="utf-8")
            with patch("miniagent.context.user_directory", return_value=profile):
                overridden = fixed_messages(workspace)
            self.assertEqual([item["content"] for item in overridden[1:]], [
                "Global instructions (AGENTS.md):\nglobal rule",
                "Project instructions (AGENTS.override.md):\noverride rule",
                "Project local instructions (AGENTS.local.md):\nlocal paths",
            ])

    def test_fixed_messages_enforces_shared_instruction_budget_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            profile = root / "profile"
            workspace = root / "workspace"
            profile.mkdir()
            workspace.mkdir()
            (workspace / "AGENTS.md").write_text("a" * 40_000, encoding="utf-8")
            (workspace / "AGENTS.local.md").write_text("b" * 30_000, encoding="utf-8")
            with patch("miniagent.context.user_directory", return_value=profile):
                with self.assertRaisesRegex(ValueError, "AGENTS.local.md exceeds 64 KB"):
                    fixed_messages(workspace)

            (workspace / "AGENTS.md").write_text("shared", encoding="utf-8")
            (workspace / "AGENTS.local.md").unlink()
            local = "AGENTS.local.md"
            try:
                (workspace / local).symlink_to(workspace / "AGENTS.md")
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                # Exercise duplicate resolved paths without Windows symlink privileges.
                local = "AGENTS.md"
            with patch("miniagent.context.user_directory", return_value=profile), \
                    patch("miniagent.context.LOCAL_INSTRUCTION_FILE", local):
                deduped = fixed_messages(workspace)
            self.assertEqual([item["content"] for item in deduped[1:]], [
                "Project instructions (AGENTS.md):\nshared",
            ])

    def test_phase_instructions_follow_transport_without_mutating_fixed_context(self):
        with tempfile.TemporaryDirectory() as workspace:
            fixed = fixed_messages(workspace)
        shared = fixed[0]["content"]
        self.assertIn(f"MiniAgent source: {Path(__file__).resolve().parents[1] / 'miniagent'}\n", shared)
        chat = ChatClient(Config(base_url=DEEPSEEK_CHAT_URL), "key")
        native = ChatClient(Config(provider="openai", model="gpt-6-luna"), "key")
        for stream in (True, False):
            prompt = chat._payload(fixed, [], stream)["messages"][0]["content"]
            self.assertTrue(prompt.startswith(shared))
            self.assertEqual(prompt.count("[commentary]"), 1)
            self.assertEqual(prompt.count("[final_answer]"), 1)
            body = native._payload(fixed, [], stream)
            self.assertEqual(body["input"][0]["content"], shared)
            self.assertIn("commentary", body["instructions"])
            self.assertIn("final_answer", body["instructions"])
            for marker in ("[commentary]", "[final_answer]"):
                self.assertNotIn(marker, shared + body["instructions"])
        self.assertEqual(fixed[0]["content"], shared)

    def test_configured_effort_requests_public_summary(self):
        client = ChatClient(Config(provider="openai", model="gpt-6-luna", reasoning_effort="high"), "key")
        body = client._payload([{"role": "user", "content": "solve"}], [], True)
        self.assertEqual(body["reasoning"], {"summary": "auto", "effort": "high"})
        self.assertTrue(body["stream"])
        self.assertEqual(body["input"][0]["content"], "solve")

    def test_chat_public_summary_is_separate_from_reasoning_and_replay(self):
        client = ChatClient(Config(base_url=DEEPSEEK_CHAT_URL, max_retries=0), "test-token")
        raw = (self.stream_chunk({"reasoning_content": "private", "reasoning_summary": "Checking."})
               + self.stream_chunk({"content": "[final_answer] Done"}, "stop") + b"data: [DONE]\n\n")
        parts, states = [], []
        with patch.object(client._opener, "open", return_value=io.BytesIO(raw)):
            message = client.complete([], on_summary=parts.append, on_thinking=states.append)["choices"][0]["message"]
        self.assertEqual(states, [True, False])
        self.assertEqual(parts, ["Checking."])
        self.assertEqual(message["reasoning_summary"], "Checking.")
        self.assertNotIn("reasoning_summary", client._payload([message], [], True)["messages"][0])

    def test_deepseek_responses_sends_legacy_automatic_polls_as_context(self):
        client = ChatClient(Config(max_retries=0), "secret-token")
        arguments = ['{"job_id":"job-1"}', '{"job_id":"job-2"}']
        observations = ['{"complete":true,"stdout":"done"}', '{"error_code":"OUTCOME_UNKNOWN"}']
        calls = [{"id": f"runtime_{index}", "type": "function",
                  "function": {"name": "poll_command", "arguments": args}}
                 for index, args in enumerate(arguments)]
        history = [{"role": "assistant", "content": None, "tool_calls": calls},
                   *[{"role": "tool", "tool_call_id": call["id"], "content": result}
                     for call, result in zip(calls, observations)]]
        self.assertEqual(client._payload(history, [], True)["input"], [
            {"type": "message", "role": "user",
             "content": f"MiniAgent runtime: Automatic poll_command observation for {args}:\n{result}"}
            for args, result in zip(arguments, observations)])
        chat = ChatClient(Config(base_url=DEEPSEEK_CHAT_URL), "secret-token")
        self.assertEqual(chat._payload(history, [], True)["messages"], history)

    def test_deepseek_responses_retries_missing_reasoning_once_for_this_request(self):
        detail = "The `reasoning_text` in the thinking mode must be passed back to the API."
        output = [{"type": "message", "role": "assistant", "phase": "final_answer",
                   "content": [{"type": "output_text", "text": "Done."}]}]
        event = {"type": "response.completed", "response": {"status": "completed", "output": output}}
        success = ("data: " + json.dumps(event) + "\n\n").encode()

        def rejected(client, message):
            return urllib.error.HTTPError(client.config.endpoint, 400, "Bad Request", {"x-request-id": "test-id"},
                                          io.BytesIO(json.dumps({"error": {"message": message}}).encode()))

        client = ChatClient(Config(max_retries=0), "secret-token")
        with patch.object(client._opener, "open", side_effect=[
                rejected(client, detail + " (request_id: provider-id)"), io.BytesIO(success), io.BytesIO(success)
        ]) as opener:
            client.complete([{"role": "user", "content": "Continue"}])
            client.complete([{"role": "user", "content": "Continue"}])
        first, fallback, later = [json.loads(call.args[0].data) for call in opener.call_args_list]
        self.assertEqual(fallback, {**first, "reasoning": {"effort": "none"}})
        self.assertEqual(later, first)

        for config, message, attempts in [(Config(), detail, 2),
                                          (Config(), "Other bad request", 1),
                                          (Config(base_url=DEEPSEEK_CHAT_URL), detail, 1)]:
            with self.subTest(endpoint=config.endpoint, message=message):
                client = ChatClient(config, "secret-token")
                with patch.object(client._opener, "open", side_effect=[
                        rejected(client, message) for _ in range(attempts)]) as opener:
                    with self.assertRaises(APIError) as failure:
                        client.complete([])
                self.assertEqual(opener.call_count, attempts)
                self.assertEqual(failure.exception.status, 400)
                self.assertEqual(failure.exception.request_id, "test-id")

    def test_deepseek_responses_does_not_retry_missing_reasoning_after_output(self):
        client = ChatClient(Config(), "secret-token")
        detail = "The reasoning_text in the thinking mode must be passed back to the API."
        events = [{"type": "response.reasoning_text.delta", "delta": "Partial reasoning"},
                  {"type": "error", "error": {"message": detail}}]
        raw = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
        with patch.object(client._opener, "open", return_value=io.BytesIO(raw)) as opener:
            with self.assertRaisesRegex(APIError, "reasoning_text"):
                client.complete([])
        opener.assert_called_once()

    def test_deepseek_responses_incomplete_stream_never_accepts_a_tool(self):
        client = ChatClient(Config(max_retries=1), "secret-token")
        item = {"type": "function_call", "call_id": "call-1", "name": "test", "arguments": "{}"}
        added = {"type": "response.output_item.added", "item": item}
        incomplete = {"type": "response.incomplete", "response": {
            "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [item]}}
        for ending, error in (([], "terminal event"), ([incomplete], "token limit")):
            with self.subTest(error=error):
                raw = "".join(f"data: {json.dumps(event)}\n\n" for event in [added, *ending]).encode()
                preview = []
                with patch.object(client._opener, "open", return_value=io.BytesIO(raw)) as opener:
                    with self.assertRaisesRegex(APIError, error):
                        client.complete([], on_tool=preview.append)
                self.assertEqual(opener.call_count, 1)
                self.assertEqual(preview, [])

    def test_deepseek_responses_json_handles_multiple_message_phases(self):
        client = ChatClient(Config(model="deepseek-v4-pro", max_retries=0), "secret-token")
        body = {"status": "completed", "output": [
            {"type": "message", "role": "assistant", "phase": phase,
             "content": [{"type": "output_text", "text": content}]}
            for phase, content in [("commentary", "Checking."), ("final_answer", "Done.")]
        ]}
        with patch.object(client._opener, "open", return_value=io.BytesIO(json.dumps(body).encode())):
            result = client.complete([], stream=False)
        message = result["choices"][0]["message"]
        self.assertEqual(message["phase"], "final_answer")
        self.assertEqual(message["content"], "Checking.\n\nDone.")
        self.assertEqual(client._payload([message], None, False)["input"], body["output"])

    def test_cancel_interrupts_response_after_urllib_closes_socket(self):
        # Some execution sandboxes forbid socket.shutdown even for local
        # socket pairs. Probe the OS capability directly, not client.cancel:
        # skip only that environment restriction, never an implementation
        # failure. Normal development/CI must still verify cancellation.
        try:
            local, peer = socket.socketpair()
        except OSError as error:
            if error.errno in (errno.EPERM, errno.EACCES):
                self.skipTest("Execution environment forbids local socket pairs; cancellation requires them")
            raise
        try:
            local.shutdown(socket.SHUT_RDWR)
        except OSError as error:
            if error.errno in (errno.EPERM, errno.EACCES):
                self.skipTest("Execution environment forbids socket.shutdown; API cancellation cannot be tested here")
            raise
        finally:
            local.close()
            peer.close()
        for operation in ('stream', 'json', 'models'):
            with self.subTest(operation=operation):
                client = ChatClient(Config(provider="openai", max_retries=0), "secret-token")
                client.cancel_event = threading.Event()
                local, peer = socket.socketpair()
                local.settimeout(3)
                connection = SimpleNamespace(sock=local, connect=lambda: None)
                client._connection(lambda *args, **kwargs: connection, 'unused').connect()
                handle = client._active_socket
                response = connection.sock.makefile('rb')
                # Mirror urllib: the reader owns the remaining reference, while
                # the socket object originally tracked by MiniAgent is closed.
                local.close()
                entered, errors = threading.Event(), []

                class Response:
                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        response.close()

                    def read(self, size):
                        entered.set()
                        return response.read(size)

                    def readline(self, size):
                        entered.set()
                        return response.readline(size)

                def request():
                    try:
                        if operation == 'models':
                            client.list_models()
                        else:
                            client.complete([], stream=operation == 'stream')
                    except BaseException as error:
                        errors.append(error)

                worker = threading.Thread(target=request, daemon=True)
                try:
                    with patch.object(client._opener, 'open', return_value=Response()):
                        worker.start()
                        self.assertTrue(entered.wait(1))
                        # Verify the bounded reader independently of shutdown;
                        # Windows may not wake select when shutdown succeeds.
                        with patch.object(client, '_active_socket'):
                            client.cancel()
                        worker.join(1)
                        self.assertFalse(worker.is_alive(), 'cancel must wake the response reader')
                    self.assertEqual(len(errors), 1)
                    self.assertIsInstance(errors[0], KeyboardInterrupt)
                    self.assertIsNone(client._active_socket)
                    self.assertEqual(handle.fileno(), -1)
                finally:
                    peer.close()
                    worker.join(4)
                    response.close()
                    client._release_socket()

    def test_tracked_reader_preserves_data_and_timeout(self):
        client = ChatClient(Config(max_retries=0), 'secret-token')
        local, peer = socket.socketpair()
        local.settimeout(0.2)
        connection = SimpleNamespace(sock=local, connect=lambda: None)
        try:
            client._connection(lambda *args, **kwargs: connection, 'unused').connect()
            with connection.sock.makefile('rb') as reader:
                peer.sendall(b'hello\n')
                self.assertEqual(reader.readline(), b'hello\n')
                with self.assertRaises(TimeoutError):
                    reader.read(1)
        finally:
            local.close()
            peer.close()
            client._release_socket()

    def test_transport_errors_are_actionable_without_leaking_exception_details(self):
        cases = [
            (ssl.SSLEOFError(8, "secret-token proxy-password"), "SSL EOF"),
            (ssl.SSLCertVerificationError(1, "secret-token"), "certificate verification"),
            (socket.gaierror(-2, "secret-token"), "DNS lookup"),
            (ConnectionRefusedError(111, "proxy-password"), "Connection refused"),
        ]
        for reason, expected in cases:
            client = ChatClient(Config(provider="openai", max_retries=0), "secret-token")
            with self.subTest(reason=type(reason).__name__), patch.object(
                    client._opener, "open", side_effect=urllib.error.URLError(reason)):
                for operation in (client.list_models, lambda: client.complete([])):
                    with self.assertRaises(APIError) as caught:
                        operation()
                    self.assertIn(expected, str(caught.exception))
                    self.assertNotIn("secret-token", str(caught.exception))
                    self.assertNotIn("proxy-password", str(caught.exception))

    def test_completion_http_failure_carries_status_and_redacted_request_id(self):
        client = ChatClient(Config(provider='openai', max_retries=0), 'secret-token')
        headers = Message()
        headers['X-Request-ID'] = 'req-secret-token'
        body = io.BytesIO(b'{"error":{"message":"failure for secret-token"}}')
        error = urllib.error.HTTPError('https://api.example.test', 502, 'retry', headers, body)
        with patch.object(client._opener, 'open', side_effect=error):
            with self.assertRaises(APIError) as caught:
                client.complete([])
        failure = caught.exception
        self.assertEqual(failure.status, 502)
        self.assertTrue(failure.request_id.startswith('req-'))
        self.assertNotIn('secret-token', failure.request_id)
        self.assertNotIn('secret-token', str(failure))

    def test_responses_tail_stall_preserves_completed_message_without_tools(self):
        from miniagent.activity import Activity
        from miniagent.transport import STREAM_TAIL_TIMEOUT
        events = [
            {'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'reasoning'}},
            {'type': 'response.reasoning_summary_text.delta', 'output_index': 0, 'summary_index': 0, 'delta': 'plan'},
            {'type': 'response.output_item.done', 'output_index': 0,
             'item': {'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': 'plan'}]}},
            {'type': 'response.output_item.added', 'output_index': 1, 'item': {'type': 'message', 'role': 'assistant'}},
            {'type': 'response.output_text.delta', 'output_index': 1, 'content_index': 0, 'delta': 'Final answer'},
            {'type': 'response.output_text.done', 'output_index': 1, 'content_index': 0, 'text': 'Final answer'},
            {'type': 'response.output_item.done', 'output_index': 1,
             'item': {'type': 'message', 'role': 'assistant', 'status': 'completed',
                      'content': [{'type': 'output_text', 'text': 'Final answer'}]}},
        ]
        lines = [line for event in events for line in f'data: {json.dumps(event)}\n\n'.encode().splitlines(True)]
        for tail_error in (TimeoutError('tail timed out'), ConnectionResetError('reset'), None):
            with self.subTest(tail_error=type(tail_error).__name__ if tail_error else 'EOF'):
                client = ChatClient(Config(provider='openai', api_mode='responses', max_retries=0), 'secret-token')
                client.activity = Activity()
                notices, timeouts = [], []
                client.notice = notices.append
                original_set = client.set_stream_timeout
                def record_timeout(value):
                    timeouts.append(value)
                    original_set(value)
                client.set_stream_timeout = record_timeout

                class StallingStream:
                    status = 200
                    headers = {}
                    def __init__(self):
                        self._lines = iter(lines)
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        return False
                    def readline(self, _size=-1):
                        try:
                            return next(self._lines)
                        except StopIteration:
                            if tail_error is not None:
                                raise tail_error
                            return b''

                streamed = []
                with patch.object(client._opener, 'open', return_value=StallingStream()):
                    result = client.complete([], on_text=streamed.append)
                message = result['choices'][0]['message']
                self.assertEqual(message['content'], 'Final answer')
                self.assertEqual(message['reasoning_summary'], 'plan')
                self.assertEqual(streamed, ['Final answer'])
                self.assertIn(STREAM_TAIL_TIMEOUT, timeouts)
                self.assertIsNone(timeouts[-1])
                self.assertTrue(any('未收到服务端结束确认' in note for note in notices))

    def test_responses_tail_never_accepts_commentary_tools_or_incomplete_message(self):
        cases = [
            ('commentary', [
                {'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'message', 'role': 'assistant'}},
                {'type': 'response.output_item.done', 'output_index': 0,
                 'item': {'type': 'message', 'role': 'assistant', 'status': 'completed', 'phase': 'commentary',
                          'content': [{'type': 'output_text', 'text': 'working...'}]}},
            ]),
            ('tool_call', [
                {'type': 'response.output_item.added', 'output_index': 0,
                 'item': {'type': 'function_call', 'call_id': 'c1', 'name': 'read_file', 'arguments': '{}'}},
                {'type': 'response.output_item.done', 'output_index': 0,
                 'item': {'type': 'function_call', 'call_id': 'c1', 'name': 'read_file', 'arguments': '{}'}},
            ]),
            ('open_message', [
                {'type': 'response.output_item.added', 'output_index': 0, 'item': {'type': 'message', 'role': 'assistant'}},
                {'type': 'response.output_text.delta', 'output_index': 0, 'content_index': 0, 'delta': 'halfway'},
            ]),
        ]
        for label, events in cases:
            with self.subTest(label=label):
                lines = [line for event in events for line in f'data: {json.dumps(event)}\n\n'.encode().splitlines(True)]
                client = ChatClient(Config(provider='openai', api_mode='responses', max_retries=0), 'secret-token')

                class StallingStream:
                    status = 200
                    headers = {}
                    def __init__(self):
                        self._lines = iter(lines)
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        return False
                    def readline(self, _size=-1):
                        try:
                            return next(self._lines)
                        except StopIteration:
                            raise TimeoutError('stalled')

                with patch.object(client._opener, 'open', return_value=StallingStream()):
                    with self.assertRaises(APIError) as caught:
                        client.complete([])
                self.assertEqual(caught.exception.status, 200)
                self.assertTrue(getattr(caught.exception, 'stream_started', False))

    def test_chat_tail_stall_preserves_completed_stop_reply_and_handles_single_line_done(self):
        from miniagent.transport import STREAM_TAIL_TIMEOUT
        stop_line = self.stream_chunk({'content': 'All done'}, 'stop')
        for tail_error in (TimeoutError('tail timed out'), ConnectionResetError('reset')):
            with self.subTest(tail_error=type(tail_error).__name__):
                client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=0), 'secret-token')
                notices, timeouts = [], []
                client.notice = notices.append
                original_set = client.set_stream_timeout
                def record_timeout(value):
                    timeouts.append(value)
                    original_set(value)
                client.set_stream_timeout = record_timeout

                class StallingChat:
                    status = 200
                    headers = {}
                    def __init__(self):
                        self._chunks = iter(stop_line.splitlines(True))
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        return False
                    def readline(self, _size=-1):
                        try:
                            return next(self._chunks)
                        except StopIteration:
                            raise tail_error

                with patch.object(client._opener, 'open', return_value=StallingChat()):
                    result = client.complete([])
                self.assertEqual(result['choices'][0]['message']['content'], 'All done')
                self.assertIn(STREAM_TAIL_TIMEOUT, timeouts)
                self.assertIsNone(timeouts[-1])
                self.assertTrue(any('未收到服务端结束确认' in note for note in notices))

        # Keep-alive gateway sending single-line data: [DONE]\n without trailing blank line.
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=0), 'secret-token')
        class SingleLineDone:
            status = 200
            headers = {}
            def __init__(self):
                self._lines = iter([stop_line.splitlines(True)[0], b'\n', b'data: [DONE]\n'])
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def readline(self, _size=-1):
                try:
                    return next(self._lines)
                except StopIteration:
                    raise TimeoutError('waiting blank line')

        with patch.object(client._opener, 'open', return_value=SingleLineDone()):
            result = client.complete([])
        self.assertEqual(result['choices'][0]['message']['content'], 'All done')

    def test_persistent_reconnect_saturates_after_extended_outage(self):
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=2), 'secret-token')
        client.persistent_reconnect = True
        failure = APIError("offline")
        failure.network_error = True
        with patch.object(client, "_sleep_retry") as wait:
            counts = client.wait_retry(failure, 0, {"generated": False}, None, 0, reconnect_attempts=2048)
        self.assertEqual(counts, (0, 2049))
        wait.assert_called_once_with(60.0)

    def test_persistent_reconnect_retries_until_network_recovers_and_honors_cancel(self):
        from miniagent.activity import Activity, footer_state
        from miniagent.security import Redactor
        from miniagent.ui import Terminal
        valid = self.stream_chunk({'content': '[final_answer]\nRecovered'}, 'stop') + b'data: [DONE]\n\n'
        failures = [
            TimeoutError('timed out'),
            urllib.error.URLError(socket.gaierror(-2, 'dns')),
            urllib.error.URLError(ssl.SSLEOFError(8, 'eof')),
            ConnectionResetError('reset'),
            io.BytesIO(b': keep-alive\n\n'),
            TimeoutError('still down'),
            io.BytesIO(valid),
        ]
        ui = Terminal(Redactor(), plain=True)
        ui._busy = True
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=2), 'secret-token')
        client.persistent_reconnect = True
        client.activity = ui.activity
        notices, delays, observed_labels, observed_footers = [], [], [], []
        client.notice = notices.append

        def fake_sleep(delay):
            delays.append(delay)
            observed_labels.append(ui.activity.label())
            observed_footers.append(footer_state(ui))

        with patch.object(client._opener, 'open', side_effect=failures) as opened, \
                patch.object(client, '_sleep_retry', side_effect=fake_sleep):
            result = client.complete([])
        self.assertEqual(opened.call_count, 7)
        self.assertEqual(delays, [2.0, 4.0, 8.0, 16.0, 32.0, 60.0])
        self.assertTrue(all('持续重连' in label and 'Esc 暂停' in label for label in observed_labels))
        self.assertTrue(all(state == '等待网络恢复（持续重连中）' for state in observed_footers))
        self.assertFalse(ui.activity.reconnecting)
        self.assertEqual(result['choices'][0]['message']['content'], 'Recovered')
        self.assertTrue(any('网络已恢复（第 6 次重连成功）' in note for note in notices))

        # Cancellation interrupts persistent reconnect immediately.
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=2), 'secret-token')
        client.persistent_reconnect = True
        client.activity = Activity()
        client.cancel_event = threading.Event()
        def cancel_on_wait(delay):
            self.assertEqual(delay, 2.0)
            self.assertTrue(client.activity.reconnecting)
            client.cancel_event.set()
        with patch.object(client._opener, 'open', side_effect=TimeoutError('offline')) as opened, \
                patch.object(client.cancel_event, 'wait', side_effect=cancel_on_wait), \
                self.assertRaises(KeyboardInterrupt):
            client.complete([])
        self.assertEqual(opened.call_count, 1)

        # Permanent TLS certificate verification error never loops even with persistent_reconnect.
        client = ChatClient(Config(provider='openai', api_mode='chat', max_retries=2), 'secret-token')
        client.persistent_reconnect = True
        with patch.object(client._opener, 'open',
                          side_effect=urllib.error.URLError(ssl.SSLCertVerificationError(1, 'cert'))) as opened:
            with self.assertRaisesRegex(APIError, 'certificate verification'):
                client.complete([])
        self.assertEqual(opened.call_count, 1)
