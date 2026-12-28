"""Synthetic media only; exercise the real attachment, tool, budget and replay paths."""
import base64
import io
import json
import tempfile
import wave
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent import audio, images
from miniagent.api import APIError, ChatClient
from miniagent.config import Config
from miniagent.core import Agent
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session, validate_attachments
from miniagent.tools import ToolRegistry
from tests.storage_case import StorageCase
from tests.test_core import call, completion
from tests.test_images import png
from tests.test_protocol_modes import rejected


def wav(pcm=None, rate=8000):
    stream = io.BytesIO()
    with wave.open(stream, 'wb') as writer:
        writer.setparams((1, 1, rate, 0, 'NONE', ''))
        writer.writeframes(pcm if pcm is not None else b'\x80' * rate)
    return stream.getvalue()


def mp3():
    # Five MPEG-1 Layer III 128 kbit/s frames, 44.1 kHz, no padding.
    return (bytes.fromhex('fffb9000') + bytes(413)) * 5


class AudioTests(StorageCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = Config(provider='openai', model='gpt-6.3-astra', image_detail='original', max_retries=0)
        self.session = self.open_session()
        redact = Redactor()
        approve = Mock(return_value=False)
        self.tools = ToolRegistry(self.root, ProcessManager(self.root, approve, redact), approve, redact, lambda: 'read-only')
        self.tools.bind_session(self.session)
        self.tools.bind_vision(self.cfg)
        self.client = Mock(config=self.cfg)
        self.ui = Mock(take_pending_inputs=Mock(return_value=[]))

    def open_session(self):
        session = Session(self.root, self.cfg.provider, self.cfg.model)
        self.addCleanup(session.close)
        return session

    def test_mixed_and_chat_mapping(self):
        self.client.complete.return_value = completion()
        agent = Agent(self.client, self.session, self.tools, [], self.ui)
        self.assertTrue(agent.run('inspect', attachments=[png(), wav(), mp3()]))
        request = self.client.complete.call_args.args[0]
        body = ChatClient(self.cfg, 'synthetic')._payload(request, self.tools.schemas, True)
        parts = body['input'][0]['content']
        self.assertEqual([p['type'] for p in parts], ['input_text', 'input_image', 'input_audio', 'input_audio'])
        self.assertEqual(parts[1]['detail'], 'original')
        self.assertTrue(parts[2]['audio_url'].startswith('data:audio/wav;base64,'))
        self.assertEqual(base64.b64decode(parts[3]['audio_url'].split(',')[1]), mp3())
        self.assertEqual(self.session.messages[0]['images']['estimates'], [256, 10, 2])
        self.assertEqual(images.reserve(self.session), 0)
        chat = replace(self.cfg, api_mode='chat')
        images.require_media(chat, 'on', [mp3()])
        parts = ChatClient(chat, 'synthetic')._payload(request, [], False)['messages'][0]['content']
        self.assertEqual(parts[1]['image_url']['detail'], 'high')
        self.assertEqual(parts[2]['input_audio']['format'], 'wav')
        self.assertEqual(parts[3]['input_audio']['format'], 'mp3')
        self.assertNotIn('audio_url', parts[3])

    def test_verified_route_and_explicit_overrides(self):
        other = replace(self.cfg, base_url='https://other.test/v1', api_mode='responses')
        for config, mode, expected in [
                (self.cfg, 'auto', 'Responses'), (self.cfg, 'off', None), (other, 'auto', None),
                (other, 'on', 'Responses'), (replace(self.cfg, model='other'), 'on', 'Chat'),
                (replace(self.cfg, api_mode='chat'), 'auto', None), (Config(), 'on', None)]:
            with self.subTest(config=config, mode=mode):
                self.assertEqual(images.audio_route(config, mode), expected)
                self.tools.bind_vision(config, mode)
                names = {t['function']['name'] for t in self.tools.schemas}
                self.assertEqual('listen_audio' in names, expected == 'Responses')
                if not expected:
                    with self.assertRaises(ValueError):
                        images.require_media(config, mode, [wav()])
                if expected != 'Responses':
                    result = self.tools.execute('listen_audio', {'path': 'x.wav'})
                    self.assertEqual(result['error_code'], 'PERMISSION_DENIED')
        with self.assertRaises(ValueError):
            images.require_media(self.cfg, 'auto', [b'0000ftypisom0000'])

    def test_audio_not_replayed_on_endpoint_rejection(self):
        client = ChatClient(self.cfg, 'synthetic')
        request = [{'role': 'user', 'content': 'clip', 'input_images': ['data:audio/wav;base64,AAAA']}]
        with patch.object(client._opener, 'open', side_effect=rejected('Responses endpoint not found', 404)) as send:
            with self.assertRaises(APIError):
                client.complete(request, [], stream=False)
        self.assertEqual(send.call_count, 1)
        self.assertTrue(client.config.uses_responses)

    def test_tool_clip_recovery_compaction_and_destination(self):
        source = self.root / 'track.wav'
        source.write_bytes(wav(b'a' * 8000 + b'b' * 8000))
        args = {'path': 'track.wav', 'start_seconds': 1, 'duration_seconds': 0.25}
        self.client.complete.side_effect = [completion(None, [call('clip1', json.dumps(args), 'listen_audio')]),
                                            APIError('interrupted'), completion()]
        with self.assertRaises(APIError):
            Agent(self.client, self.session, self.tools, [], self.ui).run('listen', attachments=[wav()])
        self.assertEqual(images.reserve(self.session), 13)
        source.unlink()
        self.session.close()
        self.session = self.open_session().load('latest')
        self.assertNotIn('base64', json.dumps(self.session.messages))
        self.assertTrue(Agent(self.client, self.session, self.tools, [], self.ui).run())
        messages = self.client.complete.call_args.args[0]
        body = ChatClient(self.cfg, 'synthetic')._payload(messages, self.tools.schemas, True)
        result = next(m for m in body['input'] if m['type'] == 'function_call_output')
        self.assertEqual(result['call_id'], 'clip1')
        text, sound = result['output']
        self.assertNotIn('tool_audio', text['text'])
        self.assertEqual(sound['type'], 'input_audio')
        self.assertEqual(base64.b64decode(sound['audio_url'].split(',')[1]), wav(b'b' * 2000))
        self.assertEqual(images.reserve(self.session), 3)
        other = replace(self.cfg, base_url='https://other.test/responses')
        projected = images.attach_tools(self.session.active_messages(), self.session, other, 'on')
        self.assertNotIn('base64', str(projected))
        self.assertIn('Audio omitted', str(projected))
        self.session.data['context_start'] = len(self.session.messages)
        self.assertEqual(images.reserve(self.session), 0)
        self.assertNotIn('tool_audio_url', str(images.attach_tools(self.session.messages, self.session, self.cfg, 'auto')))

    def test_time_range_bounds_and_path_protection(self):
        (self.root / 'long.wav').write_bytes(wav(bytes(audio.MAX_BYTES + 100)))
        result = self.tools.execute('listen_audio', {'path': 'long.wav', 'start_seconds': 500, 'duration_seconds': 1})
        self.assertTrue(result['ok'])
        self.assertEqual(result['estimated_tokens'], 10)
        for extra in [{}, {'start_seconds': 9999}, {'duration_seconds': 0}, {'duration_seconds': float('nan')},
                      {'start_seconds': -1}, {'path': '.env'}, {'path': 'missing'}, {'path': '.'}]:
            self.assertFalse(self.tools.execute('listen_audio', {'path': 'long.wav', **extra})['ok'])
        self.tools.profile = {'tools': ['view_image']}
        self.assertFalse(self.tools.execute('listen_audio', {'path': 'long.wav', 'duration_seconds': 1})['ok'])

    def test_mp3_headers_and_invalid_media(self):
        tagged = b'ID3\x04' + bytes(6) + mp3() + b'TAG' + bytes(125)
        self.assertEqual(audio.clip(io.BytesIO(tagged))[0], mp3())
        with self.assertRaises(ValueError):
            audio.clip(io.BytesIO(tagged), 1, 1)
        for data in [wav()[:-1], wav(bytes(1201), 1), mp3()[:-1], b'ID3' + bytes(20), b'RIFF0000WAVE']:
            with self.assertRaises(ValueError):
                images.snapshot(self.session, self.cfg, [data])
        with self.assertRaises(ValueError):
            images.snapshot(self.session, self.cfg, [wav(bytes(610), 1)] * 2)

    def test_latest_clips_and_video_route(self):
        (self.root / 'track.wav').write_bytes(wav())
        result = self.tools.execute('listen_audio', {'path': 'track.wav'})
        ref = result.pop('tool_audio')
        record = ToolRecord(name='listen_audio', args={'path': 'track.wav'}, result=result)
        text = ''.join(part for _, part in tool_fragments(record, detailed=True, width=100))
        self.assertIn('8000 Hz', text)
        self.assertIn('Audio', text)
        rows = [{'role': 'tool', 'tool_call_id': str(i), 'content': '{}', 'tool_audio': ref} for i in range(5)]
        self.session.messages.extend(rows)
        self.assertEqual(images.reserve(self.session), 40)
        request = images.attach_tools(rows, self.session, self.cfg, 'auto')
        self.assertIn('Audio omitted', request[0]['content'])
        self.assertTrue(all('tool_audio_url' in item for item in request[1:]))
        refs = images.snapshot(self.session, self.cfg, [b'0000ftypisom0000'])
        self.session.messages.append({'role': 'user', 'content': 'video', 'images': refs})
        self.session.data.update(status='running', active_turn={'image_id': 6})
        self.assertFalse(self.tools.audio_enabled)
        self.assertEqual(images.reserve(self.session), 4096)
        self.assertNotIn('base64', str(images.attach_tools(rows, self.session, self.cfg, 'on')))

    def test_history_rejects_wire_audio_or_invalid_estimates(self):
        refs = images.snapshot(self.session, self.cfg, [wav()])
        for message in [{'role': 'tool', 'tool_audio_url': 'x'}, {'role': 'tool', 'tool_audio': {'hash': '../bad'}},
                        {'role': 'user', 'images': {**refs, 'estimates': [True]}},
                        {'role': 'user', 'images': {**refs, 'audio_tokens': 99999}}]:
            with self.assertRaises(ValueError):
                validate_attachments([message])
