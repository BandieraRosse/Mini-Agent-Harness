"""Explicit user attachments. Only validated snapshots reach a model request."""
import base64
import hashlib
import os
import re
import tempfile
from pathlib import Path

from .config import GPT_MODELS, GEMINI_MODELS, CLIPROXY_OPUS_MODEL

MAX_BYTES = 4 * 1024 * 1024
MAX_IMAGES = 4
TOKENS_PER_IMAGE = 4096


def supported(config, mode):
    if mode != "auto":
        return mode == "on"
    if config.provider == "deepseek":
        return config.model == "deepseek-flash"
    return config.model in (*GPT_MODELS, *GEMINI_MODELS, CLIPROXY_OPUS_MODEL) or config.model.startswith(
        ("gpt-4o", "gpt-4.1", "gpt-5", "gpt-6"))


def require_images(config, mode):
    if not supported(config, mode):
        raise ValueError("当前模型未启用图片输入。请切换模型，或确认接口支持后用 --vision on 启动。")


def mime(data):
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError("图片为空或超过 4 MiB。")
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR" and data[-8:-4] == b"IEND":
        return "image/png"
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X"):
        return "image/webp"
    raise ValueError("请使用 PNG、JPEG 或 WebP 图片。")


def read_image(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError("图片必须是普通文件。")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    mime(data)
    return data


def _destination(config):
    return hashlib.sha256(config.endpoint.encode()).hexdigest()


def _path(session, digest):
    root = session.directory / (session.data["id"] + ".images")
    path = root / digest
    if root.is_symlink() or path.is_symlink() or path.resolve() != path:
        raise ValueError("图片归档路径无效。")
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


def snapshot(session, config, images):
    if not 1 <= len(images) <= MAX_IMAGES:
        raise ValueError("每次最多附加 4 张图片。")
    for data in images:
        mime(data)
        if any(secret.encode() in data for secret in session.redact.secrets if len(secret) >= 8):
            raise ValueError("图片包含已知密钥，请先移除。")
    refs = []
    for data in images:
        digest = hashlib.sha256(data).hexdigest()
        if session.enabled:
            _save(_path(session, digest), data)
        else:
            session.image_memory[digest] = data
        refs.append(digest)
    return {"hashes": refs, "destination": _destination(config)}


def validate_refs(refs):
    if not isinstance(refs, dict) or set(refs) != {"hashes", "destination"}:
        raise ValueError("图片记录无效。")
    hashes = refs["hashes"]
    if not isinstance(hashes, list) or not 1 <= len(hashes) <= MAX_IMAGES:
        raise ValueError("图片数量无效。")
    for digest in [*hashes, refs["destination"]]:
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("图片摘要无效。")


def archived(session, index, config=None):
    if type(index) is not int or not 1 <= index <= len(session.messages):
        raise ValueError("图片消息编号无效。")
    refs = session.messages[index - 1].get("images")
    validate_refs(refs)
    if config and refs["destination"] != _destination(config):
        raise ValueError("图片所属接口已变化，请在新任务中明确重新附加。")
    result = []
    for digest in refs["hashes"]:
        data = session.image_memory.get(digest)
        if data is None:
            data = read_image(_path(session, digest))
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("图片归档已损坏，请重新附加。")
        result.append(data)
    return result


def active_id(session):
    if session.data["status"] in ("complete", "resumed", "idle"):
        return None
    return (session.data.get("active_turn") or {}).get("image_id")


def reserve(session):
    index = active_id(session)
    if index is None:
        return 0
    if type(index) is not int or not 1 <= index <= len(session.messages):
        raise ValueError("图片消息编号无效。")
    refs = session.messages[index - 1].get("images")
    validate_refs(refs)
    return len(refs["hashes"]) * TOKENS_PER_IMAGE


def attach(messages, session, config, mode):
    index = active_id(session)
    if index is None:
        return messages
    require_images(config, mode)
    urls = [f"data:{mime(data)};base64," + base64.b64encode(data).decode("ascii")
            for data in archived(session, index, config)]
    original = session.messages[index - 1]["content"]
    for position, item in enumerate(messages):
        if item["role"] == "user" and item.get("content") == original:
            result = list(messages)
            result[position] = {**item, "input_images": urls}
            return result
    # Keep tool-result groups intact even when compaction archived the original turn.
    return [*messages, {"role": "user", "content": f"Images for user message #{index}.", "input_images": urls}]


def parts(text, urls, *, responses):
    if responses:
        return [{"type": "input_text", "text": text},
                *({"type": "input_image", "image_url": url} for url in urls)]
    return [{"type": "text", "text": text},
            *({"type": "image_url", "image_url": {"url": url}} for url in urls)]
