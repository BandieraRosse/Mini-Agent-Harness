"""Explicit user attachments. Only validated snapshots reach a model request."""
import base64
import hashlib
import io
import json
import os
import re
import tempfile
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


def _av_mime(data):
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if len(data) >= 10 and (data.startswith(b"ID3") or (data[0] == 255 and data[1] & 230 == 226)):
        return "audio/mpeg"
    if len(data) >= 16 and data[4:8] == b"ftyp" and data[8:12] in (b"isom", b"mp41", b"mp42", b"iso2", b"avc1"):
        return "video/mp4"
    if data.startswith(bytes.fromhex("1a45dfa3")) and b"webm" in data[:128]:
        return "video/webm"
    raise ValueError("请使用 PNG、JPEG、WebP、WAV、MP3、MP4 或 WebM。")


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
    sound = sum(n for data, n in zip(images, estimates) if mime(data).startswith('audio/'))
    if sound > (_remaining_audio(session) if followup else audio.MAX_TOKENS):
        raise ValueError('一次请求的音频总预算为 20 分钟。')
    refs = {'hashes': [_store_bytes(session, data) for data in images], 'destination': _destination(config),
            'estimates': estimates, 'audio_tokens': sound}
    if any(mime(data).startswith('video/') for data in images):
        refs['video'] = True
    return refs


def _store_bytes(session, data):
    digest = hashlib.sha256(data).hexdigest()
    if session.enabled:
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


def validate_refs(refs):
    if not isinstance(refs, dict) or set(refs) - {'estimates', 'audio_tokens', 'video'} != {"hashes", "destination"}:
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
    for digest in [*hashes, refs["destination"]]:
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("媒体摘要无效。")


def archived(session, index, config=None):
    if type(index) is not int or not 1 <= index <= len(session.messages):
        raise ValueError("媒体消息编号无效。")
    refs = session.messages[index - 1].get("images")
    validate_refs(refs)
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
    total = 0
    active = session.active_messages() if hasattr(session, "active_messages") else session.messages
    for item in active:
        if item.get("role") == "tool" and isinstance(item.get("tool_image"), dict):
            tokens = item["tool_image"].get("estimated_tokens", TOKENS_PER_IMAGE)
            total += tokens if isinstance(tokens, int) and tokens > 0 else TOKENS_PER_IMAGE
    return total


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


def _remaining_audio(session):
    return audio.MAX_TOKENS - sum(session.messages[i - 1]['images'].get('audio_tokens', 0) for i in active_ids(session))


def active_video(session):
    return any(session.messages[i - 1]['images'].get('video') for i in active_ids(session))


def _audio_window(session, active):
    remaining = _remaining_audio(session)
    if remaining < 0:
        raise ValueError('本轮音频超过 20 分钟，请缩短后重新提交。')
    if active_video(session):  # A video routes the entire request to Chat.
        return {}
    clips = {}
    for item in reversed(active):
        if item.get('role') != 'tool' or not (ref := item.get('tool_audio')):
            continue
        validate_tool_audio(ref)
        remaining -= ref['estimated_tokens']
        if remaining < 0 or len(clips) >= MAX_IMAGES:
            break
        clips[item['tool_call_id']] = ref
    return clips


def budget(session, mode='auto'):
    """Reserve media independently and identify it without reading any attachment bytes."""
    count = active_count(session)
    active = session.active_messages() if hasattr(session, 'active_messages') else session.messages
    pictures = [(m['tool_call_id'], m['tool_image']) for m in active if m.get('tool_image')]
    audio_refs = _audio_window(session, active)
    users = [(i, session.messages[i - 1]['images']) for i in active_ids(session)]
    if not (users or pictures or audio_refs):
        return 0, None, 0
    total = sum(ref['estimated_tokens'] for ref in audio_refs.values())
    for _, ref in pictures:
        tokens = ref.get('estimated_tokens')
        total += tokens if type(tokens) is int and tokens > 0 else TOKENS_PER_IMAGE
    for _, refs in users:
        total += sum(refs['estimates']) if 'estimates' in refs else len(refs['hashes']) * TOKENS_PER_IMAGE
    stamp = hashlib.sha256(json.dumps([mode, users, pictures, audio_refs], sort_keys=True).encode()).hexdigest()
    return total, stamp, count + len(pictures) + len(audio_refs)


def reserve(session):
    return budget(session)[0]


def matches_budget(messages, request, media):
    if not media[0]:
        return request is messages
    count = sum(len(m.get('input_images', ())) + int('tool_image_url' in m or 'tool_audio_url' in m)
                for m in request)
    return count == media[2]


def _url(data, kind):
    return f'data:{kind};base64,' + base64.b64encode(data).decode('ascii')


def _audio_observation(item, ref, session, config):
    if not ref:
        return {**item, 'content': item['content'] + '\nAudio omitted (capability or context limit).'}
    data = load_digest(session, ref['hash'], config, ref['destination'])
    if mime(data) != ref['mime'] or _estimate(data) != ref['estimated_tokens']:
        raise ValueError('工具音频元数据不匹配。')
    return {**item, 'tool_audio_url': _url(data, ref['mime'])}


def attach_tools(messages, session, config, mode):
    messages = attach_tool_images(messages, session, config, mode)
    active = session.active_messages() if hasattr(session, 'active_messages') else session.messages
    ids = {m['tool_call_id'] for m in active if m.get('role') == 'tool' and m.get('tool_audio')}
    if not ids:
        return messages
    clips = _audio_window(session, active) if audio_route(config, mode) == 'Responses' else {}
    result = list(messages)
    for pos, item in enumerate(messages):
        if item.get('role') == 'tool' and (key := item.get('tool_call_id')) in ids:
            ref = clips.get(key)
            if ref and ref['destination'] not in _destinations(config):
                ref = None
            result[pos] = _audio_observation(item, ref, session, config)
    return result


def attach_tool_images(messages, session, config, mode, *, max_bytes=20 * 1024 * 1024):
    active = session.active_messages() if hasattr(session, "active_messages") else session.messages
    refs = {
        item["tool_call_id"]: item["tool_image"]
        for item in active
        if item.get("role") == "tool" and isinstance(item.get("tool_image"), dict) and item.get("tool_call_id")
    }
    if not refs or not supported(config, mode):
        return messages
    result = None
    for position, item in enumerate(messages):
        if item.get("role") != "tool" or item.get("tool_call_id") not in refs:
            continue
        ref = refs[item["tool_call_id"]]
        try:
            validate_tool_image(ref)
            data = load_digest(session, ref["hash"], config, ref["destination"], max_bytes=max_bytes)
            media_type = mime(data, max_bytes=max_bytes)
        except ValueError:
            continue
        if not media_type.startswith('image/'):
            continue
        url = _url(data, media_type)
        if result is None:
            result = list(messages)
        result[position] = {**item, "tool_image_url": url, "tool_image_detail": ref.get("detail", "high")}
    return messages if result is None else result


def attach(messages, session, config, mode):
    for index in active_ids(session):
        messages = _attach_one(messages, session, config, mode, index)
    return messages


def _attach_one(messages, session, config, mode, index):
    batch = archived(session, index, config)
    require_media(config, mode, batch)
    urls = [_url(data, mime(data)) for data in batch]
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
