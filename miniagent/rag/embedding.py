"""Explicit, endpoint-bound embedding clients. No chat credentials or redirects."""

from array import array
import hashlib
import json
import math
import urllib.request

from ..config import _validate_base_url, user_directory
from ..transport import _NoRedirect


def settings(url, model):
    endpoint = _validate_base_url(url)
    if not endpoint.endswith(("/embeddings", "/api/embed")) or not model or not model.isprintable():
        raise ValueError("请指定完整 /embeddings 或 /api/embed 地址和模型名")
    return dict(url=endpoint, model=model)


def key_file(url):
    digest = hashlib.sha256(url.encode()).hexdigest()
    return user_directory() / "keys" / f"embedding-{digest}.key"


def normalize(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 16384:
        raise ValueError("向量维度无效")
    if any(type(v) not in (int, float) for v in values):
        raise ValueError("向量格式无效")
    length = math.hypot(*values)
    if not length or not math.isfinite(length):
        raise ValueError("无效向量")
    return array("f", (v / length for v in values))


def decode(data, count, ollama):
    if ollama:
        rows = data["embeddings"]
    else:
        ordered = sorted(data["data"], key=lambda x: x["index"])
        if [item["index"] for item in ordered] != list(range(count)):
            raise ValueError("向量序号错误")
        rows = [item["embedding"] for item in ordered]
    if len(rows) != count:
        raise ValueError("向量数目错误")
    return [normalize(row) for row in rows]


def embed(config, texts, tools):
    url, model = config["url"], config["model"]
    settings(url, model)
    path = key_file(url)
    key = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    payload = json.dumps(dict(model=model, input=texts), ensure_ascii=False)
    if tools.redact(payload) != payload or key and key in payload:
        raise ValueError("输入含受保护内容")
    tools._authorize_web(f"Embedding POST {url}\n{model} · {len(texts)} 条\n{payload}")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    try:
        req = urllib.request.Request(url, payload.encode(), headers)
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=30) as response:
            data = json.loads(response.read(8 << 20))
        return decode(data, len(texts), url.endswith("/api/embed"))
    except (OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError):
        raise ValueError("向量请求失败，请检查服务、凭据与响应格式") from None


def similarity(blob, query):
    values = array("f", blob)
    if len(values) != len(query):
        raise ValueError("向量维度已变，请重建索引")
    return sum(a * b for a, b in zip(values, query))
