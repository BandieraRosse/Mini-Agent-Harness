"""Plan a media request from active snapshots, encoding bytes only after the fit check."""
import hashlib
import json
import stat
from functools import partial
from itertools import islice

from . import audio, images

# Local starting limits, not provider capabilities. 32 MiB of Base64 fits one
# maximum-size tool image or five full WAV clips, and more small observations.
MAX_BASE64_BYTES = 32 * 1024 * 1024
MAX_MEDIA_TOKENS = 24_000
MAX_TOOL_IMAGES = 12
MAX_COMPARISON_BATCHES = 3
MAX_TOOL_CLIPS = 8

_ACTIONS = {
    'destination_changed': 'Do not forward automatically. Ask before reading for this destination.',
    'unsupported_route': 'Use a compatible model and route.',
    'snapshot_unavailable': 'Snapshot unavailable. Read the current file only if appropriate.',
    'clip_limit': 'Listen again if needed.',
    'image_limit': 'Inspect this batch first. Request only missing images in a smaller batch.',
    'token_limit': 'Use a shorter clip or smaller image, or reduce active media.',
    'transfer_limit': 'Use a smaller file or shorter clip, or reduce active media.',
    'duplicate': 'Use the attached observation identified by attached_to.',
    'previously_sent': 'Attached earlier, not repeated here. Use prior findings; re-read only for missing details.',
    'history_only': 'No recorded delivery. Re-read only if needed.',
    'auxiliary_request': 'Use the text only for this request.',
}


def encoded_size(size):
    return 4 * ((size + 2) // 3)


def _snapshot_size(session, digest):
    if digest in session.image_memory:
        return len(session.image_memory[digest])
    info = images._path(session, digest).stat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise ValueError('媒体归档缺失。')
    return info.st_size


def _candidates(session, messages, images_only):
    active = session.active_messages() if hasattr(session, 'active_messages') else session.messages
    ids = None if messages is None else {m['tool_call_id'] for m in messages if m.get('role') == 'tool'}
    for item in reversed(active):
        if item.get('role') != 'tool':
            continue
        key = item['tool_call_id']
        if ids is not None and key not in ids:
            continue
        if 'tool_image' in item:
            yield key, 'image', item['tool_image']
        elif not images_only and 'tool_audio' in item:
            yield key, 'audio', item['tool_audio']


def _enabled(session, mode, config):
    if mode == 'off':
        return {'image': False, 'audio': False}
    return {'image': not config or images.supported(config, mode),
            'audio': not images.active_video(session) and (not config or images.audio_route(config, mode) == 'Responses')}


def _media_omissions(session, candidates, include_pending):
    keys = {key for key, _, _ in candidates}
    if not keys:
        return {}
    if not include_pending:
        return dict.fromkeys(keys, 'auxiliary_request')
    # Select new observations first. Only confirmed images can later fill spare capacity.
    boundary = max(images.last_work_reply(session), (session.data.get('active_turn') or {}).get('start', 0))
    pending = {m['tool_call_id'] for m in session.messages[boundary:] if 'tool_audio' in m or 'tool_image' in m}
    old = keys - pending
    if not old:
        return {}
    sent = {key for m in session.messages for field in ('audio_receipt', 'image_receipt') for key in m.get(field, ())}
    return {key: 'previously_sent' if key in sent else 'history_only' for key in old}


def _image_batches(session):
    """Walk consecutive image-only calls; follow-ups and other work end the comparison."""
    start = (session.data.get('active_turn') or {}).get('start', 0)
    for index in range(len(session.messages) - 1, start - 1, -1):
        item = session.messages[index]
        if item['role'] == 'tool':
            continue
        calls = item.get('tool_calls')
        if not calls or any(c['function']['name'] != 'view_image' for c in calls):
            return
        yield item


def _comparison_ids(session):
    batches = _image_batches(session)
    latest = next(batches, {})
    # Intersect with the last receipt, not the union of history. Once an image
    # falls out of a request it must not silently reappear when capacity returns.
    delivered = set(latest.get('image_receipt', ()))
    keys = set()
    for batch in islice(batches, MAX_COMPARISON_BATCHES - 1):
        previous = delivered.intersection(c['id'] for c in batch['tool_calls'])
        if not previous:
            break
        keys.update(previous)
    return keys


def plan(session, mode='auto', config=None, messages=None, *, images_only=False, include_pending=True):
    users = images.active_batches(session, config, include_pending=include_pending)
    window = Window(users, mode)
    candidates = list(_candidates(session, messages, images_only))
    if not candidates:
        return window
    destinations = images._destinations(config) if config else None
    enabled = _enabled(session, mode, config)
    excluded = _media_omissions(session, candidates, include_pending)
    size_of = partial(_snapshot_size, session)
    for _, refs in users:
        window.bytes_left -= sum(encoded_size(size_of(digest)) for digest in refs['hashes'])
    for key, kind, ref in candidates:
        try:
            validate = images.validate_tool_image if kind == 'image' else images.validate_tool_audio
            validate(ref)
            if destinations and ref['destination'] not in destinations:
                window.omitted[key] = 'destination_changed'
            elif key in excluded:
                window.omitted[key] = excluded[key]
            elif not enabled[kind]:
                window.omitted[key] = 'unsupported_route'
            else:
                window.consider(key, kind, ref, size_of)
        except (ValueError, OSError):
            window.omitted[key] = 'snapshot_unavailable'
    if window.selected and enabled['image']:
        window.extend_comparison(candidates, _comparison_ids(session), size_of)
    return window


class Window:
    def __init__(self, users, mode):
        self.users = users
        self.mode = mode
        self.user_count = sum(len(ref['hashes']) for _, ref in users)
        self.user_tokens = sum(sum(ref['estimates']) if 'estimates' in ref else len(ref['hashes']) * images.TOKENS_PER_IMAGE
                               for _, ref in users)
        self.audio_left = audio.MAX_TOKENS - sum(ref.get('audio_tokens', 0) for _, ref in users)
        if self.audio_left < 0:
            raise ValueError('本轮音频超过 20 分钟，请缩短后重新提交。')
        self.tokens_left = MAX_MEDIA_TOKENS - self.user_tokens
        self.bytes_left = MAX_BASE64_BYTES
        self.slots = {'audio': MAX_TOOL_CLIPS, 'image': MAX_TOOL_IMAGES}
        self.selected = {}
        self.omitted = {}
        self.seen = {}
        self.duplicates = {}
        self.comparison = set()

    def extend_comparison(self, candidates, keys, size_of):
        if not keys:
            return
        seen = {ref['hash'] for kind, ref, _, _ in self.selected.values() if kind == 'image'}
        for key, kind, ref in candidates:
            if kind != 'image' or key not in keys or self.omitted.get(key) != 'previously_sent':
                continue
            if ref['hash'] in seen:
                continue  # A fresh view at another detail also supersedes the old snapshot.
            try:
                self.consider(key, kind, ref, size_of)
            except (ValueError, OSError):
                continue
            if key in self.selected:
                self.comparison.add(key)
                seen.add(ref['hash'])
                del self.omitted[key]
            else:
                self.omitted[key] = 'previously_sent'

    def consider(self, key, kind, ref, size_of):
        identity = (kind, ref['hash'], ref.get('detail', 'high'))
        if identity in self.seen:
            self.duplicates[key] = self.seen[identity]
            return
        if not self.slots[kind]:
            self.omitted[key] = 'clip_limit' if kind == 'audio' else 'image_limit'
            return
        tokens = ref.get('estimated_tokens')
        if type(tokens) is not int or tokens <= 0:
            tokens = images.TOKENS_PER_IMAGE
        if tokens > self.tokens_left or (kind == 'audio' and tokens > self.audio_left):
            self.omitted[key] = 'token_limit'
            return
        size = size_of(ref['hash'])
        if size != ref.get('bytes', size):
            self.omitted[key] = 'snapshot_unavailable'
            return
        if encoded_size(size) > self.bytes_left:
            self.omitted[key] = 'transfer_limit'
            return
        self.selected[key] = (kind, ref, tokens, size)
        self.seen[identity] = key
        self.slots[kind] -= 1
        self.tokens_left -= tokens
        self.bytes_left -= encoded_size(size)
        if kind == 'audio':
            self.audio_left -= tokens

    def budget(self):
        if not (self.users or self.selected or self.omitted):
            return 0, None, 0
        total = self.user_tokens + sum(entry[2] for entry in self.selected.values())
        state = [self.mode, self.users, self.selected, self.omitted, self.duplicates]
        stamp = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        return total, stamp, self.user_count + len(self.selected)

    def _status(self, key):
        if key in self.selected:
            return {'media_status': 'attached'}
        if key in self.duplicates:
            target = self.duplicates[key]
            if target in self.selected:
                return dict(media_status='omitted', reason='duplicate', attached_to=target,
                            next_action=_ACTIONS['duplicate'])
            key = target
        if reason := self.omitted.get(key):
            status = 'previously_attached' if reason == 'previously_sent' else 'omitted'
            return dict(media_status=status, reason=reason, next_action=_ACTIONS[reason])

    def attach(self, messages, session, config, *, max_bytes=20 * 1024 * 1024):
        attachments = {}
        for key, (kind, ref, _, size) in list(self.selected.items()):
            # New images are inserted first. Never send history alone if they failed to load.
            if key in self.comparison and not attachments:
                del self.selected[key]
                self.omitted[key] = 'previously_sent'
                continue
            try:
                attachments[key] = _attachment(session, config, kind, ref, size, max_bytes)
            except (ValueError, OSError):
                del self.selected[key]
                self.omitted[key] = 'previously_sent' if key in self.comparison else 'snapshot_unavailable'
        return self.project(messages, attachments)

    def record_media(self, reply):
        # Commit only with the validated work reply, never during sizing or on failure.
        for kind in ('audio', 'image'):
            field = kind + '_receipt'
            reply.pop(field, None)
            keys = [key for key, entry in self.selected.items() if entry[0] == kind]
            if keys:
                reply[field] = keys + [key for key, target in self.duplicates.items() if target in keys]

    def project(self, messages, attachments=None):
        """Use the same status text for estimation and the wire, never for persistence."""
        if not self.selected and not self.omitted:
            return messages
        result = list(messages)
        for pos, item in enumerate(messages):
            if item.get('role') != 'tool':
                continue
            key = item['tool_call_id']
            if status := self._status(key):
                content = _observation(item['content'], status)
                result[pos] = {**item, 'content': content, **(attachments or {}).get(key, {})}
        return result


def _attachment(session, config, kind, ref, size, max_bytes):
    limit = audio.MAX_BYTES if kind == 'audio' else max_bytes
    data = images.load_digest(session, ref['hash'], config, ref['destination'], max_bytes=limit)
    mime = images.mime(data, max_bytes=limit)
    if len(data) != size or not mime.startswith(kind + '/') or mime != ref.get('mime', mime):
        raise ValueError('工具媒体元数据不匹配。')
    if kind == 'audio':
        if images._estimate(data) != ref['estimated_tokens']:
            raise ValueError('工具音频时长不匹配。')
        return {'tool_audio_url': images._url(data, mime)}
    return {'tool_image_url': images._url(data, mime), 'tool_image_detail': ref.get('detail', 'high')}


def _observation(content, status):
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        value = {'observation': content}
    return json.dumps({**value, **status}, ensure_ascii=False, separators=(',', ':'))
