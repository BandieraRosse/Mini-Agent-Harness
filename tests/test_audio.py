"""Synthetic media only; exercise the real attachment, tool, budget and replay paths."""
import base64
import io
import json
import tempfile
import wave
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent import audio, goals, images, media_window
from miniagent.api import APIError, ChatClient
from miniagent.config import Config
from miniagent.core import Agent
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session, validate_attachments
from miniagent.tools import ToolRegistry
from miniagent.tools.dispatch import observation
from tests.storage_case import StorageCase
from tests.test_core import call, completion
from tests.test_images import png
from tests.test_protocol_modes import rejected
from tests.test_view_image import make_png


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

    def test_chat_retries_invalid_reply_then_stops_sending_user_audio(self):
        chat = replace(self.cfg, api_mode='chat')
        self.client.config = chat
        self.client.complete.side_effect = [completion(''), completion(None, [call('read')]), completion()]
        agent = Agent(self.client, self.session, self.tools, [], self.ui)
        agent.vision = 'on'
        with self.assertRaisesRegex(APIError, 'empty answer'):
            agent.run('inspect', attachments=[wav()])
        self.assertEqual(images.reserve(self.session), 10)
        self.assertTrue(agent.run())
        encoder = ChatClient(chat, 'synthetic')
        bodies = [encoder._payload(c.args[0], [], False) for c in self.client.complete.call_args_list]
        self.assertEqual(['input_audio' in str(b) for b in bodies], [True, True, False])

    def test_goal_review_does_not_reread_work_audio(self):
        self.ui.has_pending_inputs.return_value = False
        self.client.complete.side_effect = [completion('heard'), completion('{"status":"complete","reason":"verified"}')]
        agent = Agent(self.client, self.session, self.tools, [], self.ui)
        with patch.object(images, 'read_image', wraps=images.read_image) as load:
            self.assertTrue(goals.pursue(agent, 'inspect', attachments=[wav()]))
        self.assertEqual(load.call_count, 1)
        work, review = self.client.complete.call_args_list
        self.assertIn('data:audio/', str(work.args[0]))
        self.assertNotIn('input_images', str(review.args[0]))

    def test_tool_clip_recovery_compaction_and_destination(self):
        source = self.root / 'track.wav'
        source.write_bytes(wav(b'a' * 8000 + b'b' * 8000))
        args = {'path': 'track.wav', 'start_seconds': 1, 'duration_seconds': 0.25}
        self.client.complete.side_effect = [completion(None, [call('clip1', json.dumps(args), 'listen_audio')]),
                                            APIError('interrupted'), completion()]
        with self.assertRaises(APIError):
            Agent(self.client, self.session, self.tools, [], self.ui).run('listen', attachments=[wav()])
        self.assertEqual(images.reserve(self.session), 3)  # only the interrupted tool clip is pending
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
        self.assertEqual(json.loads(text['text'])['media_status'], 'attached')
        self.assertEqual(sound['type'], 'input_audio')
        self.assertEqual(base64.b64decode(sound['audio_url'].split(',')[1]), wav(b'b' * 2000))
        self.assertEqual(images.reserve(self.session), 0)
        self.assertNotIn('input_images', str(messages))
        self.session.close()
        self.session = self.open_session().load('latest')
        with patch.object(images, 'load_digest', side_effect=AssertionError('audio read after resume')):
            resumed = images.attach_tools(self.session.active_messages(), self.session, self.cfg, 'auto')
        old = next(m for m in resumed if m.get('tool_call_id') == 'clip1')
        self.assertEqual(json.loads(old['content'])['reason'], 'previously_sent')
        other = replace(self.cfg, base_url='https://other.test/responses')
        projected = images.attach_tools(self.session.active_messages(), self.session, other, 'on')
        self.assertNotIn('base64', str(projected))
        meta = json.loads(next(m['content'] for m in projected if m.get('tool_call_id') == 'clip1'))
        self.assertEqual(meta['media_status'], 'omitted')
        self.assertEqual(meta['reason'], 'destination_changed')
        self.assertEqual(images.budget(self.session, 'on', other)[0], 0)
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

    def test_pcm_limit_is_reusable_and_continuation_is_frame_exact(self):
        rate = 44100
        frames = (audio.MAX_BYTES - 44) // 6
        path = self.root / 'master.wav'
        with wave.open(str(path), 'wb') as writer:
            writer.setparams((2, 3, rate, 0, 'NONE', ''))
            writer.writeframes(bytes(6 * frames) + b'abcdef' * 100)
        args = {'path': path.name}
        failure = self.tools.execute('listen_audio', args)
        self.assertFalse(failure['ok'])
        self.assertEqual(failure['error_code'], 'MEDIA_TOO_LARGE')
        self.assertEqual(failure['source_duration_seconds'], (frames + 100) / rate)
        limit = failure['max_clip_seconds']
        self.assertEqual(limit, frames / rate)
        self.assertIn(str(limit), failure['next_action'])
        first = self.tools.execute('listen_audio', {**args, 'duration_seconds': limit})
        self.assertEqual((first['sample_rate'], first['channels'], first['bit_depth']), (rate, 2, 24))
        self.assertEqual(first['bytes'], 44 + frames * 6)
        self.assertEqual(first['source_duration_seconds'], failure['source_duration_seconds'])
        self.assertEqual(first['max_clip_seconds'], limit)
        self.assertFalse(first['end_of_file'])
        self.assertEqual(first['next_start_seconds'], limit)
        last = self.tools.execute('listen_audio', {**args, 'start_seconds': first['next_start_seconds']})
        self.assertTrue(last['end_of_file'])
        self.assertIsNone(last['next_start_seconds'])
        self.assertEqual(last['duration_seconds'], 100 / rate)
        self.assertEqual(images.load_digest(self.session, last['tool_audio']['hash'])[44:], b'abcdef' * 100)

    def test_duration_and_mp3_limits_give_media_specific_actions(self):
        path = self.root / 'sound'
        path.write_bytes(wav(bytes(1201), 1))
        result = self.tools.execute('listen_audio', {'path': path.name})
        self.assertEqual(result['error_code'], 'MEDIA_TOO_LARGE')
        self.assertEqual(result['max_clip_seconds'], 1200)
        for data, code in [(b'ID3' + bytes(audio.MAX_BYTES), 'MEDIA_TOO_LARGE'), (b'bad', 'UNSUPPORTED_FILE')]:
            path.write_bytes(data)
            result = self.tools.execute('listen_audio', {'path': path.name})
            self.assertEqual(result['error_code'], code)
            self.assertIn('MP3', result['next_action'])
            self.assertNotIn('duration_seconds', result['next_action'])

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

    def media_row(self, key, data):
        name = 'view_image' if images.mime(data).startswith('image/') else 'listen_audio'
        (self.root / 'source').write_bytes(data)
        result = self.tools.execute(name, {'path': 'source'})
        self.assertTrue(result['ok'], result)
        row = observation(key, result, 0, 0, False)
        self.session.messages.append(row)
        return row

    def test_media_stays_paired_through_edit_and_repeated_observation(self):
        (self.root / 'frame.png').write_bytes(png())
        (self.root / 'clip.wav').write_bytes(wav())
        self.tools.permission_mode = lambda: 'ask'
        self.tools.approve.return_value = True
        calls = [call('first', '{"path":"frame.png"}', 'view_image'),
                 call('listen', '{"path":"clip.wav"}', 'listen_audio'),
                 call('edit', '{"path":"code.py","content":"x = 1"}', 'write_file'),
                 call('again', '{"path":"frame.png"}', 'view_image')]
        usage = dict(input_tokens=7000, output_tokens=32)
        self.client.complete.side_effect = [*(dict(completion(None, [c]), usage=usage) for c in calls), completion()]
        agent = Agent(self.client, self.session, self.tools, [], self.ui)
        self.assertTrue(agent.run('inspect and edit'))
        self.assertEqual((self.root / 'code.py').read_text(encoding='utf-8'), 'x = 1')
        final = self.client.complete.call_args.args[0]
        body = ChatClient(self.cfg, 'synthetic')._payload(final, self.tools.schemas, True)
        results = {m['call_id']: m['output'] for m in body['input'] if m['type'] == 'function_call_output'}
        self.assertEqual(list(results), ['first', 'listen', 'edit', 'again'])
        self.assertEqual(json.loads(results['first'])['reason'], 'previously_sent')
        self.assertEqual(json.loads(results['listen'])['reason'], 'previously_sent')
        self.assertNotIn('audio_receipt', str(final))
        audio_per_request = [sum('tool_audio_url' in m for m in c.args[0]) for c in self.client.complete.call_args_list]
        self.assertEqual(audio_per_request, [0, 0, 1, 0, 0])
        heard = self.client.complete.call_args_list[2].args[0]
        heard_body = ChatClient(self.cfg, 'synthetic')._payload(heard, self.tools.schemas, True)
        attached = next(m for m in heard_body['input'] if m.get('call_id') == 'listen' and 'output' in m)
        self.assertEqual(attached['output'][1]['type'], 'input_audio')
        self.assertEqual(results['again'][1]['type'], 'input_image')
        self.assertNotIn('media_status', results['edit'])
        metrics = [r for group in self.session.data['request_metrics'].values() for r in group]
        self.assertEqual([r['media_tokens'] for r in metrics], [0, 256, 10, 0, 256])
        self.assertEqual([r['calibrated'] for r in metrics], [0, 0, 0, 0, 0])
        self.assertNotIn('media_status', str(self.session.messages))
        self.assertNotIn('base64', str(self.session.data))

    def test_ten_images_retry_and_duplicate_receipts(self):
        rows = [self.media_row(f'i{i}', make_png(128 + i, 32)) for i in range(10)]
        rows.append(self.media_row('repeat', make_png(128, 32)))
        rows.append(self.media_row('missing', make_png(200, 32)))
        aux = images.auxiliary(rows, self.session, self.cfg, 'auto')
        self.assertNotIn('base64', str(aux))
        self.assertEqual(json.loads(aux[0]['content'])['reason'], 'auxiliary_request')
        first = images.window(self.session, 'auto', self.cfg, rows)
        self.assertEqual(len(first.selected), 11)
        images._path(self.session, rows[-1]['tool_image']['hash']).unlink()
        request = first.attach(rows, self.session, self.cfg)
        self.assertEqual(sum('tool_image_url' in m for m in request), 10)
        retry = images.window(self.session, 'auto', self.cfg, rows)
        self.assertEqual(retry.attach(rows, self.session, self.cfg), request)
        reply = dict(role='assistant', content='recorded')
        retry.record_media(reply)
        self.assertCountEqual(reply['image_receipt'], [m['tool_call_id'] for m in rows[:-1]])
        self.session.messages.append(reply)
        with patch.object(images, 'load_digest', side_effect=AssertionError('replayed image')):
            history = images.attach_tools(rows, self.session, self.cfg, 'auto')
        self.assertEqual([json.loads(m['content'])['reason'] for m in history],
                         ['previously_sent'] * 11 + ['history_only'])

    def test_mixed_window_limits_recent_unique_and_subset(self):
        rows = [self.media_row(f'i{i}', make_png(128 + i, 32))
                for i in range(media_window.MAX_TOOL_IMAGES + 1)]
        clips = [self.media_row(f'a{i}', wav(bytes([i]) * 8000)) for i in range(media_window.MAX_TOOL_CLIPS + 1)]
        duplicate = self.media_row('again', wav(bytes([1]) * 8000))
        rows.extend([*clips, duplicate, {'role': 'tool', 'tool_call_id': 'edit', 'content': '{"ok":true}'}])
        window = media_window.plan(self.session, 'auto', self.cfg, rows)
        budget = window.budget()
        self.assertEqual(budget[0], 256 * media_window.MAX_TOOL_IMAGES + 10 * media_window.MAX_TOOL_CLIPS)
        request = window.attach(rows, self.session, self.cfg)
        self.assertEqual(budget, window.budget())
        self.assertEqual([r['tool_call_id'] for r in rows], [r['tool_call_id'] for r in request])
        self.assertIs(request[-1], rows[-1])
        self.assertTrue(images.matches_budget(rows, request, budget))
        content = {m['tool_call_id']: json.loads(m['content']) for m in request[:-1]}
        self.assertEqual(content['i0']['reason'], 'image_limit')
        self.assertEqual(content['a0']['reason'], 'clip_limit')
        self.assertEqual(content['a1']['reason'], 'duplicate')
        self.assertEqual(content['a1']['attached_to'], 'again')
        self.assertIn('tool_audio_url', request[-2])
        for row in request[:-1]:
            meta = content[row['tool_call_id']]
            self.assertTrue(meta['ok'])
            attached = 'tool_audio_url' in row or 'tool_image_url' in row
            self.assertEqual(meta['media_status'], 'attached' if attached else 'omitted')
        self.assertNotIn('media_status', str(self.session.messages))
        subset = media_window.plan(self.session, 'auto', self.cfg, clips[:2])
        self.assertEqual(subset.budget()[0], 20)
        self.assertEqual(set(subset.selected), {'a0', 'a1'})

    def test_user_priority_audio_tokens_and_base64_padding(self):
        data = wav(bytes(1200), 1)
        refs = images.snapshot(self.session, self.cfg, [data])
        self.session.messages.append({'role': 'user', 'content': 'input', 'images': refs})
        self.session.data.update(status='running', active_turn={'image_id': 1})
        self.media_row('shot', png())
        self.media_row('song', wav())
        expected = len(base64.b64encode(data)) + len(base64.b64encode(png()))
        for capacity, tokens in [(expected, 12256), (expected - 1, 12000)]:
            with patch.object(media_window, 'MAX_BASE64_BYTES', capacity):
                window = media_window.plan(self.session, 'auto', self.cfg)
                request = images.attach(self.session.messages, self.session, self.cfg, 'auto')
                request = window.attach(request, self.session, self.cfg)
                self.assertEqual(window.budget()[0], tokens)
                self.assertTrue(images.matches_budget(self.session.messages, request, window.budget()))
                self.assertEqual(json.loads(request[2]['content'])['reason'], 'token_limit')
                self.assertIn('input_images', request[0])
                if capacity < expected:
                    self.assertEqual(json.loads(request[1]['content'])['reason'], 'transfer_limit')
        with patch.object(media_window, 'MAX_MEDIA_TOKENS', 12255):
            window = media_window.plan(self.session, 'auto', self.cfg)
            self.assertEqual(window.omitted['shot'], 'token_limit')

    def test_route_and_destination_filter_before_snapshot_access(self):
        rows = [self.media_row('pic', png()), self.media_row('clip', mp3())]
        other = replace(self.cfg, base_url='https://other.test/v1', api_mode='responses')
        with patch.object(images, 'load_digest', side_effect=AssertionError('unavailable media read')):
            for cfg, mode, reason in [(other, 'on', 'destination_changed'), (self.cfg, 'off', 'unsupported_route')]:
                window = media_window.plan(self.session, mode, cfg)
                self.assertEqual(window.budget()[0], 0)
                for item in window.attach(rows, self.session, cfg):
                    self.assertEqual(json.loads(item['content'])['reason'], reason)
        chat = replace(self.cfg, api_mode='chat')
        window = media_window.plan(self.session, 'on', chat)
        self.assertEqual(window.budget()[0], 256)
        pic, clip = window.attach(rows, self.session, chat)
        self.assertIn('tool_image_url', pic)
        self.assertNotIn('tool_audio_url', clip)
        self.assertEqual(json.loads(clip['content'])['reason'], 'unsupported_route')

    def test_snapshot_failure_never_uses_changed_source_or_dangling_duplicate(self):
        pic = self.media_row('shot', png())
        clip = self.media_row('song', wav())
        self.media_row('again', wav())
        images._path(self.session, pic['tool_image']['hash']).unlink()
        with patch.object(images, 'load_digest', side_effect=AssertionError('budget read payload')):
            window = media_window.plan(self.session, 'auto', self.cfg)
        self.assertEqual(window.budget()[0], 10)
        images._path(self.session, clip['tool_audio']['hash']).write_bytes(wav(bytes(8000)))
        request = window.attach(self.session.messages, self.session, self.cfg)
        self.assertEqual(window.budget()[0], 0)
        self.assertNotIn('base64', str(request))
        for item in request:
            result = json.loads(item['content'])
            self.assertEqual(result['reason'], 'snapshot_unavailable')
            self.assertTrue(result['next_action'])
            self.assertNotIn('attached_to', result)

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
        self.assertEqual(images.reserve(self.session), 10)
        request = images.attach_tools(rows, self.session, self.cfg, 'auto')
        self.assertEqual([json.loads(item['content'])['attached_to'] for item in request[:-1]], ['4'] * 4)
        self.assertEqual(['tool_audio_url' in item for item in request], [False] * 4 + [True])
        refs = images.snapshot(self.session, self.cfg, [b'0000ftypisom0000'])
        self.session.messages.append({'role': 'user', 'content': 'video', 'images': refs})
        self.session.data.update(status='running', active_turn={'image_id': 6})
        self.assertFalse(self.tools.audio_enabled)
        self.assertEqual(images.reserve(self.session), 4096)
        self.assertNotIn('base64', str(images.attach_tools(rows, self.session, self.cfg, 'on')))

    def test_auxiliary_requests_leave_images_and_audio_pending(self):
        refs = images.snapshot(self.session, self.cfg, [wav(), png(), mp3()])
        self.session.messages.append(dict(role='user', content='inspect', images=refs))
        self.session.data.update(status='running', active_turn={'image_id': 1})
        self.media_row('listen', wav())
        with patch.object(images, 'load_digest', side_effect=AssertionError('tool audio read')):
            _, budget = images.preview(self.session.messages, self.session, self.cfg, 'auto', include_pending=False)
            request = images.auxiliary(self.session.messages, self.session, self.cfg, 'auto')
        self.assertEqual(budget[0], 0)
        self.assertNotIn('input_images', request[0])
        self.assertEqual(json.loads(request[1]['content'])['reason'], 'auxiliary_request')
        self.assertEqual(images.reserve(self.session), 278)
        self.assertEqual(images.archived(self.session, 1), [wav(), png(), mp3()])

    def test_only_video_remains_after_mixed_batch(self):
        refs = images.snapshot(self.session, self.cfg, [png(), b'0000ftypisom0000', wav()])
        self.session.messages.extend([dict(role='user', content='mix', images=refs), dict(role='assistant', content='ok')])
        self.session.data.update(status='running', active_turn={'image_id': 1})
        (_, remaining), = images.active_batches(self.session, self.cfg)
        self.assertEqual(images.load_batch(self.session, remaining, self.cfg), [b'0000ftypisom0000'])
        self.assertEqual(images.reserve(self.session), 4096)

    def test_legacy_mixed_batch_not_replayed(self):
        refs = images.snapshot(self.session, self.cfg, [wav(), png(), mp3()])
        refs.pop('audio_indices')
        self.session.messages.extend([dict(role='user', content='old', images=refs), dict(role='assistant', content='ok')])
        self.session.data.update(status='running', active_turn={'image_id': 1})
        with patch.object(images, 'read_image', side_effect=AssertionError('budget loaded whole snapshot')):
            self.assertEqual(images.reserve(self.session), 0)
        for pos in (0, 2):
            images._path(self.session, refs['hashes'][pos]).unlink()
        request = images.attach(self.session.messages, self.session, self.cfg, 'auto')
        self.assertNotIn('input_images', request[0])
        self.assertNotIn('audio_indices', refs)

    def test_user_audio_filtered_in_mixed_batches_and_new_followup_eligible(self):
        raw = self.session.messages
        first = images.snapshot(self.session, self.cfg, [png(), wav(bytes(1200), 1)])
        raw.append(dict(role='user', content='first', images=first))
        self.session.data.update(status='running', active_turn={'image_id': 1})
        raw.append(dict(role='assistant', tool_calls=[call('runtime_abc', '{}', 'poll_command')]))
        self.assertEqual(images.reserve(self.session), 12256)
        raw.append(dict(role='assistant', content='heard'))
        images._path(self.session, first['hashes'][1]).unlink()  # no access after delivery, even for budgeting
        second = images.snapshot(self.session, self.cfg, [mp3()], followup=True)
        raw.append(dict(role='user', content='second', images=second))
        self.session.data['active_turn'].update(earlier_image_ids=[1], image_id=4)
        request = images.attach(raw, self.session, self.cfg, 'auto')
        self.assertEqual(images.reserve(self.session), 2)
        self.assertNotIn('input_images', request[0])
        self.assertTrue(request[3]['input_images'][0].startswith('data:audio/mpeg'))
        raw.append(dict(role='assistant', content='done'))
        self.assertEqual(images.reserve(self.session), 0)
        self.assertNotIn('data:audio/', str(images.attach(raw, self.session, self.cfg, 'auto')))

    def test_explicit_relisten_same_file_gets_one_new_upload(self):
        (self.root / 'clip.wav').write_bytes(wav())
        args = '{"path":"clip.wav"}'
        self.client.complete.side_effect = [completion(None, [call(k, args, 'listen_audio')]) for k in ('a', 'b')] + [completion()]
        with patch.object(images, 'load_digest', wraps=images.load_digest) as load:
            self.assertTrue(Agent(self.client, self.session, self.tools, [], self.ui).run('compare'))
        self.assertEqual(load.call_count, 2)
        final = self.client.complete.call_args.args[0]
        rows = [m for m in final if m['role'] == 'tool']
        self.assertEqual(json.loads(rows[0]['content'])['reason'], 'previously_sent')
        self.assertEqual([m['tool_call_id'] for m in rows if 'tool_audio_url' in m], ['b'])
        self.assertEqual(images.reserve(self.session), 0)

    def test_unsent_clip_is_not_claimed_or_replayed_later(self):
        rows = [self.media_row('clip', wav())]
        with patch.object(media_window, 'MAX_TOOL_CLIPS', 0):
            window = media_window.plan(self.session, 'auto', self.cfg)
            self.assertEqual(window.omitted['clip'], 'clip_limit')
            reply = dict(role='assistant', content='no audio', audio_receipt=['clip'])
            window.record_media(reply)
        self.session.messages.append(reply)
        self.assertNotIn('audio_receipt', reply)
        projected = images.attach_tools(rows, self.session, self.cfg, 'auto')
        self.assertEqual(json.loads(projected[0]['content'])['reason'], 'history_only')
        self.assertNotIn('tool_audio_url', projected[0])

    def test_history_rejects_wire_audio_or_invalid_estimates(self):
        refs = images.snapshot(self.session, self.cfg, [wav()])
        for message in [{'role': 'tool', 'tool_audio_url': 'x'}, {'role': 'tool', 'tool_audio': {'hash': '../bad'}},
                        {'role': 'user', 'images': {**refs, 'estimates': [True]}},
                        {'role': 'assistant', 'audio_receipt': [True]},
                        {'role': 'assistant', 'image_receipt': [True]},
                        {'role': 'user', 'images': {**refs, 'audio_indices': [-1]}},
                        {'role': 'user', 'images': {**refs, 'audio_indices': [False]}},
                        {'role': 'user', 'images': {**refs, 'audio_tokens': 99999}}]:
            with self.assertRaises(ValueError):
                validate_attachments([message])
