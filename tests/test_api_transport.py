import ssl
import errno
import io
import json
import socket
import threading
from types import SimpleNamespace
import urllib.error
import urllib.response
from email.message import Message
from unittest.mock import patch

from miniagent.api import APIError, ChatClient
from miniagent.config import Config
from tests.api_case import APICase, DEEPSEEK_CHAT_URL


class TransportTests(APICase):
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
