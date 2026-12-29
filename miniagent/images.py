"""Explicit user attachments. Only validated snapshots reach a model request."""
import base64
import hashlib
import io
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path

from . import audio
from .config import GPT_MODELS, GEMINI_MODELS, CLIPROXY_SONNET_MODEL, CLIPROXY_OPUS_MODEL, PROVIDERS

VERIFIED_AUDIO = {('openai', PROVIDERS['openai'][0], 'gpt-6.3-astra')}

MAX_BYTES = audio.MAX_BYTES
MAX_IMAGES = 4
TOKENS_PER_IMAGE = 4096


def supported(config, mode):
    if mode != "auto":
        return mode == "on"
    provider = getattr(config, "provider", None)
    model = getattr(config, "model", "") or ""
    if provider == "deepseek":
        return model == "deepseek-flash"
    known = (*GPT_MODELS, *GEMINI_MODELS, CLIPROXY_SONNET_MODEL, CLIPROXY_OPUS_MODEL)
    prefixes = ("gpt-4o", "gpt-4.1", "gpt-5", "gpt-6", "gemini-4-", "gemini-helium",
                "claude-opus-5-5", "claude-sonnet-5-5")
    return model in known or model.startswith(prefixes)


def require_images(config, mode):
    if not supported(config, mode):
        raise ValueError("当前模型未启用媒体输入。请切换模型，或确认接口支持后用 --vision on 启动。")


def mime(data, *, max_bytes=MAX_BYTES):
    if not 0 < len(data) <= max_bytes:
        mb = max_bytes // (1024 * 1024)
        raise ValueError(f"媒体为空或超过 {mb} MiB。")
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR" and data[-8:-4] == b"IEND":
        return "image/png"
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X"):
        return "image/webp"
    return _av_mime(data)


def _audio_mime(data):
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if len(data) >= 10 and (data.startswith(b"ID3") or (data[0] == 255 and data[1] & 230 == 226)):
        return "audio/mpeg"


def _av_mime(data):
    if kind := _audio_mime(data):
        return kind
    if kind := _video_mime(data):
        return kind
    raise ValueError("请使用 PNG、JPEG、WebP、WAV、MP3、MP4 或 WebM。")


def _video_mime(data):
    if len(data) >= 16 and data[4:8] == b"ftyp" and data[8:12] in (b"isom", b"mp41", b"mp42", b"iso2", b"avc1"):
        return "video/mp4"
    if data.startswith(bytes.fromhex("1a45dfa3")) and b"webm" in data[:128]:
        return "video/webm"


def audio_route(config, mode):
    if mode == 'off' or getattr(config, 'provider', None) != 'openai':
        return None
    verified = (config.provider, config.api_base, config.model) in VERIFIED_AUDIO
    if config.uses_responses and (verified or (mode == 'on' and not config.automatic)):
        return 'Responses'
    return 'Chat' if mode == 'on' else None


def allows_video(config, mode):
    return mode == 'on' and config.provider == 'openai' and (not config.uses_responses or config.automatic)


def require_media(config, mode, batch):
    require_images(config, mode)
    kinds = {mime(data).split('/')[0] for data in batch}
    if 'video' in kinds and not allows_video(config, mode):
        raise ValueError('视频需要兼容 Chat 接口并指定 --vision on。')
    if 'audio' in kinds and not audio_route(config, mode):
        raise ValueError('音频需要已验证的 Astra Responses 接口，或确认接口兼容后指定 --vision on。')


def read_image(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError("媒体必须是普通文件。")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    mime(data)
    return data


def _destination(config):
    return hashlib.sha256(config.api_base.encode()).hexdigest()


def _destinations(config):
    # Old snapshots used the full URL. Never accept a different service prefix.
    return {_destination(config), *(hashlib.sha256((config.api_base + path).encode()).hexdigest()
                                    for path in ("/responses", "/chat/completions"))}


def _path(session, digest):
    root = session.directory / (session.data["id"] + ".media")
    path = root / digest
    if root.is_symlink() or path.is_symlink() or path.resolve() != path:
        raise ValueError("媒体归档路径无效。")
    return path


def _save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def validate_batch(session, images):
    if not 1 <= len(images) <= MAX_IMAGES:
        raise ValueError("每次最多附加 4 个附件。")
    for data in images:
        mime(data)
        if any(secret.encode() in data for secret in session.redact.secrets if len(secret) >= 8):
            raise ValueError("媒体包含已知密钥，请先移除。")


def _estimate(data):
    kind = mime(data)
    if kind.startswith('audio/'):
        return audio.clip(io.BytesIO(data))[1]['estimated_tokens']
    if kind.startswith('image/'):
        from .tools.vision import parse_dimensions, patch_tokens
        if dims := parse_dimensions(data, kind):
            return patch_tokens(*dims)
    return TOKENS_PER_IMAGE


def snapshot(session, config, images, *, followup=False):
    validate_batch(session, images)
    estimates = [_estimate(data) for data in images]
    positions = [i for i, data in enumerate(images) if mime(data).startswith('audio/')]
    sound = sum(estimates[i] for i in positions)
    if sound > (_remaining_audio(session) if followup else audio.MAX_TOKENS):
        raise ValueError('一次请求的音频总预算为 20 分钟。')
    refs = {'hashes': [_store_bytes(session, data) for data in images], 'destination': _destination(config),
            'estimates': estimates, 'audio_tokens': sound}
    if positions:
        refs['audio_indices'] = positions
    if any(mime(data).startswith('video/') for data in images):
        refs['video'] = True
    return refs


def _store_bytes(session, data):
    digest = hashlib.sha256(data).hexdigest()
    if session.enabled:
        # On Windows a concurrent first mkdir can change resolve() mid-check.
        # Serialize only archive writes, including same-digest check and replace.
        with session.media_write_lock:
            session._ensure_writer()
            path = _path(session, digest)
            if not path.exists():
                _save(path, data)
    else:
        session.image_memory[digest] = data
    return digest


def snapshot_one(session, config, data, *, max_bytes=MAX_BYTES, kind='image'):
    media_type = mime(data, max_bytes=max_bytes)
    if not media_type.startswith(kind + '/'):
        raise ValueError('工具媒体类型不匹配。')
    if any(secret.encode() in data for secret in session.redact.secrets if len(secret) >= 8):
        raise ValueError("媒体包含已知密钥，请先移除。")
    digest = _store_bytes(session, data)
    return {"hash": digest, "destination": _destination(config)}


def _validate_tool_ref(ref):
    if not isinstance(ref, dict):
        raise ValueError('工具媒体记录无效。')
    for key in ('hash', 'destination'):
        value = ref.get(key)
        if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
            raise ValueError('工具媒体摘要无效。')


def validate_tool_audio(ref):
    _validate_tool_ref(ref)
    if set(ref) != {'hash', 'destination', 'mime', 'estimated_tokens'} or ref['mime'] not in ('audio/wav', 'audio/mpeg'):
        raise ValueError('工具音频记录无效。')
    _validate_estimates([ref['estimated_tokens']], 1)


def validate_tool_image(ref):
    _validate_tool_ref(ref)
    media_type = ref.get("mime")
    if media_type is not None and (not isinstance(media_type, str) or not media_type.startswith("image/")):
        raise ValueError("工具图片类型无效。")
    detail = ref.get("detail")
    if detail is not None and detail not in ("high", "original"):
        raise ValueError("工具图片清晰度无效。")


def load_digest(session, digest, config=None, destination=None, *, max_bytes=MAX_BYTES):
    if config and destination not in _destinations(config):
        raise ValueError("媒体所属接口已变化，请重新读取媒体。")
    data = session.image_memory.get(digest)
    if data is None:
        path = _path(session, digest)
        if not path.is_file() or path.is_symlink():
            raise ValueError("媒体归档缺失，请重新读取媒体。")
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        mime(data, max_bytes=max_bytes)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("媒体归档已损坏，请重新读取媒体。")
    return data


def _validate_estimates(values, count):
    if not isinstance(values, list) or len(values) != count or any(
            type(n) is not int or not 1 <= n <= audio.MAX_SECONDS * audio.TOKENS_PER_SECOND for n in values):
        raise ValueError('媒体预算无效。')


def validate_receipts(message):
    for field in ('audio_receipt', 'image_receipt'):
        if field not in message:
            continue
        keys = message[field]
        if message['role'] != 'assistant' or not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ValueError(f'Invalid {field}')


def validate_refs(refs):
    if not isinstance(refs, dict) or set(refs) - {'estimates', 'audio_tokens', 'audio_indices', 'video'} != {"hashes", "destination"}:
        raise ValueError("媒体记录无效。")
    if 'video' in refs and refs['video'] is not True:
        raise ValueError('视频标记无效。')
    hashes = refs["hashes"]
    if not isinstance(hashes, list) or not 1 <= len(hashes) <= MAX_IMAGES:
        raise ValueError("媒体数量无效。")
    if 'estimates' in refs:
        _validate_estimates(refs['estimates'], len(hashes))
    sound = refs.get('audio_tokens', 0)
    if type(sound) is not int or not 0 <= sound <= sum(refs.get('estimates', ())):
        raise ValueError('音频预算无效。')
    if 'audio_indices' in refs:
        _check_positions(refs, sound)
    for digest in [*hashes, refs["destination"]]:
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("媒体摘要无效。")


def _check_positions(refs, sound):
    positions = refs['audio_indices']
    estimates = refs.get('estimates', [])
    if (not isinstance(positions, list) or not positions
            or any(type(i) is not int or not 0 <= i < len(estimates) for i in positions)
            or positions != sorted(set(positions)) or sum(estimates[i] for i in positions) != sound):
        raise ValueError('音频附件位置无效。')


def archived(session, index, config=None):
    if type(index) is not int or not 1 <= index <= len(session.messages):
        raise ValueError("媒体消息编号无效。")
    refs = session.messages[index - 1].get("images")
    validate_refs(refs)
    return load_batch(session, refs, config)


def load_batch(session, refs, config):
    if config and refs["destination"] not in _destinations(config):
        raise ValueError("媒体所属接口已变化，请在新任务中明确重新附加。")
    result = []
    for digest in refs["hashes"]:
        data = session.image_memory.get(digest)
        if data is None:
            data = read_image(_path(session, digest))
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("媒体归档已损坏，请重新附加。")
        result.append(data)
    return result


def active_id(session):
    if session.data["status"] in ("complete", "resumed", "idle"):
        return None
    return (session.data.get("active_turn") or {}).get("image_id")


def reserve_tool_images(session):
    return sum(tokens for kind, _, tokens, _ in window(session).selected.values() if kind == 'image')


def active_ids(session):
    latest = active_id(session)
    if latest is None:
        return ()
    previous = session.data['active_turn'].get('earlier_image_ids', [])
    if not isinstance(previous, list) or len(previous) >= MAX_IMAGES:
        raise ValueError('媒体消息编号无效。')
    return (*previous, latest)


def active_count(session):
    total = 0
    for index in active_ids(session):
        if type(index) is not int or not 1 <= index <= len(session.messages):
            raise ValueError('媒体消息编号无效。')
        refs = session.messages[index - 1].get('images')
        validate_refs(refs)
        total += len(refs['hashes'])
    if total > MAX_IMAGES:
        raise ValueError('本轮最多附加 4 个附件。')
    return total


def last_work_reply(session):
    # Archive positions survive compaction. Runtime-generated polls are not model replies.
    usage = session.data.get('message_usage', {})
    for pos in range(len(session.messages) - 1, -1, -1):
        message = session.messages[pos]
        if message.get('role') != 'assistant':
            continue
        calls = message.get('tool_calls') or []
        if str(pos) in usage or not calls or not all(c['id'].startswith('runtime_') for c in calls):
            return pos + 1
    return 0


def _remaining_audio(session):
    last = last_work_reply(session)
    return audio.MAX_TOKENS - sum(session.messages[i - 1]['images'].get('audio_tokens', 0)
                                  for i in active_ids(session) if i > last)


@lru_cache(maxsize=32)
def _video_file(path):
    # Mixed video batches have no per-item video flags. Cache only the header classification.
    if not path.is_file():
        raise ValueError('媒体归档缺失。')
    with path.open('rb', buffering=0) as stream:
        return bool(_video_mime(stream.read(128)))


def _videos_only(session, refs, config):
    if not refs.get('video'):
        return None
    if config and refs['destination'] not in _destinations(config):
        raise ValueError('媒体所属接口已变化，请在新任务中明确重新附加。')
    positions = []
    for i, digest in enumerate(refs['hashes']):
        data = session.image_memory.get(digest)
        video = _video_mime(data) if data is not None else _video_file(_path(session, digest))
        if video:
            positions.append(i)
    if not positions:
        raise ValueError('视频附件元数据不匹配，请重新附加。')
    subset = {**refs, 'audio_tokens': 0}
    subset.pop('audio_indices', None)
    for key in ('hashes', 'estimates'):
        if key in refs:
            subset[key] = [refs[key][i] for i in positions]
    return subset


def active_batches(session, config=None, *, include_pending=True):
    active_count(session)
    ids = active_ids(session)
    if not ids:
        return []
    last = last_work_reply(session) if include_pending else len(session.messages)
    batches = []
    for index in ids:
        refs = session.messages[index - 1]['images']
        if index <= last:
            refs = _videos_only(session, refs, config)
        if refs:
            batches.append((index, refs))
    return batches


def active_video(session):
    return any(session.messages[i - 1]['images'].get('video') for i in active_ids(session))


def window(session, mode='auto', config=None, messages=None, *, images_only=False, include_pending=True):
    from .media_window import plan
    return plan(session, mode, config, messages, images_only=images_only, include_pending=include_pending)


def budget(session, mode='auto', config=None):
    """Use snapshot metadata, probing headers only for mixed video batches."""
    return window(session, mode, config).budget()


def reserve(session, mode='auto', config=None):
    return budget(session, mode, config)[0]


def preview(messages, session, config, mode, *, include_pending=True):
    selection = window(session, mode, config, messages, include_pending=include_pending)
    return selection.project(messages), selection.budget()


def matches_budget(messages, request, media):
    if media[1] is None:
        return request is messages
    count = sum(len(m.get('input_images', ())) + int('tool_image_url' in m or 'tool_audio_url' in m)
                for m in request)
    return count == media[2]


def _url(data, kind):
    return f'data:{kind};base64,' + base64.b64encode(data).decode('ascii')


def attach_tools(messages, session, config, mode):
    return window(session, mode, config, messages).attach(messages, session, config)


def attach_tool_images(messages, session, config, mode, *, max_bytes=20 * 1024 * 1024):
    selection = window(session, mode, config, messages, images_only=True)
    return selection.attach(messages, session, config, max_bytes=max_bytes)


def auxiliary(messages, session, config, mode):
    selection = window(session, mode, config, messages, include_pending=False)
    request = attach(messages, session, config, mode, batches=selection.users)
    return selection.attach(request, session, config)


def attach(messages, session, config, mode, *, batches=None):
    if batches is None:
        batches = active_batches(session, config)
    for index, refs in batches:
        batch = load_batch(session, refs, config)
        require_media(config, mode, batch)
        if not refs.get('audio_tokens') and any(mime(data).startswith('audio/') for data in batch):
            raise ValueError('音频附件元数据不匹配，请重新附加。')
        messages = _attach_one(messages, session, index, [_url(data, mime(data)) for data in batch])
    return messages


def _attach_one(messages, session, index, urls):
    original = session.messages[index - 1]["content"]
    for position, item in enumerate(messages):
        if item["role"] == "user" and item.get("content") == original and 'input_images' not in item:
            result = list(messages)
            result[position] = {**item, "input_images": urls}
            return result
    # Keep tool-result groups intact even when compaction archived the original turn.
    return [*messages, {"role": "user", "content": f"Media for user message #{index}.", "input_images": urls}]


def parts(text, urls, *, responses, detail='auto'):
    encode = _response_part if responses else _chat_part
    return [{'type': 'input_text' if responses else 'text', 'text': text},
            *(encode(url, detail) for url in urls)]


def _response_part(url, detail):
    if url.startswith('data:audio/'):
        return {'type': 'input_audio', 'audio_url': url}
    if not url.startswith('data:image/'):
        raise ValueError('Responses 不支持视频附件。')
    part = {'type': 'input_image', 'image_url': url}
    if detail != 'auto':
        part['detail'] = detail
    return part


def _chat_part(url, detail):
    if url.startswith("data:audio/"):
        fmt = "wav" if url.startswith("data:audio/wav;") else "mp3"
        return {"type": "input_audio", "input_audio": {"format": fmt, "data": url.split(",", 1)[1]}}
    field = "video_url" if url.startswith("data:video/") else "image_url"
    item = {'url': url}
    if field == 'image_url' and detail != 'auto':
        item['detail'] = 'high'
    return {'type': field, field: item}
