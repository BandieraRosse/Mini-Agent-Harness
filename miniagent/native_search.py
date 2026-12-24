"""Bounded display-only projection of one Responses search trace."""
import os
import re
from time import monotonic
from urllib.parse import urlsplit

from .security import Redactor

CITATION_TYPES = ("url_citation", "web_search_result_location")
OPTION = "web_search_call.action.sources"
ACTIONS = ("search", "open_page", "find_in_page", "unknown")
TERMINAL = ("completed", "failed")
STATES = ("not_observed", "empty", "present", "invalid")
MAX_ACTIONS = 64
MAX_LINKS = 20
_SECRET = re.compile(r"(?i)(?:bearer\s+|(?:token|key|secret|password|signature|auth|credential|session|sig)\s*[:=]|https?://[^/\s]*@)")
_redact = Redactor()


def include_sources(payload, base):
    if base == os.getenv("MINIAGENT_SEARCH_SOURCES_BASE", base) and {"type": "web_search"} in payload.get("tools", ()):
        payload["include"] = list(dict.fromkeys([*payload.get("include", ()), OPTION]))


REQUEST_LABELS = {"requested": "已请求来源，响应未提供", "disabled": "未请求来源",
                  "unsupported": "接口不支持来源扩展"}


def record_request(message, payload, disabled):
    trace = message.get("native_search")
    if trace and {"type": "web_search"} in payload.get("tools", ()):
        state = "unsupported" if "sources" in disabled else "disabled"
        trace["source_request"] = "requested" if OPTION in payload.get("include", ()) else state


def clean(value, limit=512):
    if not isinstance(value, str):
        return ""
    text = "".join(c for c in value if c.isprintable()).strip()
    if _SECRET.search(text) or re.search(r"https?://\S*[?#]", text, re.I):
        return "[REDACTED]"
    return _redact(text)[:limit].rstrip()


def url(value):
    if not isinstance(value, str) or not value.isprintable() or any(c.isspace() for c in value):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname or "\\" in parts.netloc:
            return ""
        base = parts.netloc.rsplit("@", 1)[-1]
        result = f"{parts.scheme}://{base}{parts.path}"
        return result if len(result) <= 1024 and clean(result, 1024) == result else ""
    except ValueError:
        return ""


def links(rows):
    found = {}
    for row in rows:
        if isinstance(row, dict) and (address := url(row.get("url"))):
            found.setdefault(address, {"url": address, "title": clean(row.get("title"), 160)})
    return list(found.values())[:MAX_LINKS], len(found)


def sources(raw):
    fields = [raw[k] for k in ("sources", "results") if k in raw]
    if "page" in raw:
        fields.append([raw["page"]])
    if not fields:
        return [], None, "not_observed"
    visible, count = links(row for field in fields if isinstance(field, list) for row in field)
    if count:
        return visible, count, "present"
    if all(field == [] for field in fields):
        return [], 0, "empty"
    return [], None, "invalid"


def queries(raw):
    values = raw.get("queries", [])
    words = [raw.get("query"), *(values if isinstance(values, list) else [])]
    unique = list(dict.fromkeys(q for word in words if (q := clean(word))))
    if unique:
        return unique[:20], "present", len(unique) > 20
    if "queries" not in raw and "query" not in raw:
        return [], "not_observed", False
    return [], "empty" if values == [] and "query" not in raw else "invalid", False


def project(raw):
    items, n, state = sources(raw)
    words, qstate, cut = queries(raw)
    action = raw.get("type")
    if not action and words:
        action = "search"
    ms = raw.get("observed_ms")
    return dict(id=raw.get("id"), output_index=raw.get("index"), action=action if action in ACTIONS else "unknown",
                status=raw.get("status", "unknown"), conflict=raw.get("conflict", False),
                target=url(raw.get("url")), queries=words, queries_state=qstate, queries_truncated=cut,
                sources=items, sources_count=n, sources_state=state, sources_truncated=bool(n and n > MAX_LINKS),
                observed_ms=ms, timing_basis="client_monotonic" if ms is not None else None)


def _annotations(item):
    parts = item.get("content")
    for part in parts if isinstance(parts, list) else ():
        refs = part.get("annotations") if isinstance(part, dict) else None
        for ref in refs if isinstance(refs, list) else ():
            if isinstance(ref, dict) and ref.get("type") in CITATION_TYPES:
                yield ref


def _merge(row, item, final):
    action = item.get("action")
    action = action if isinstance(action, dict) else {}
    for source, keys in ((item, ("results", "page")), (action, ("type", "url", "queries", "query", "sources"))):
        for key in keys:
            if key in source:
                if key in row and row[key] != source[key]:
                    row["conflict"] = True
                    if not final and row[key]:
                        continue
                row[key] = source[key]
    status = item.get("status")
    if status in TERMINAL:
        if row.get("status", status) != status:
            row["conflict"] = True
        row["status"] = status


class Trace:
    """ID and output index aliases are local to a single model response."""

    def __init__(self):
        self.rows = []
        self.unlinked = self.truncated = False
        self.refs = []

    def _find(self, key, value):
        if value is not None:
            return next((r for r in self.rows if r.get(key) == value), None)

    def _lookup(self, identifier, index):
        by_id = self._find("id", identifier)
        by_index = self._find("index", index)
        if by_index is not None and identifier and by_index.get("id", identifier) != identifier:
            by_index["conflict"] = True
            return by_id, True
        if by_id is not None and by_index is not None and by_id is not by_index:
            if by_id.get("index", index) != index:
                return by_id, True
            by_id.update({k: v for k, v in by_index.items() if k not in by_id})
            self.rows.remove(by_index)
        return (by_id if by_id is not None else by_index), False

    def _resolve(self, identifier, index):
        if not identifier and index is None:
            self.unlinked = True
            return None
        row, conflict = self._lookup(identifier, index)
        if row is None:
            if len(self.rows) >= MAX_ACTIONS:
                self.truncated = True
                return None
            row = {}
            self.rows.append(row)
        if identifier:
            row["id"] = identifier
        if conflict:
            row["conflict"] = True
        elif index is not None:
            row.setdefault("index", index)
        return row

    def observe(self, item, index, *, final=False, notice=None):
        identifier = item.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[\w.:-]{1,128}", identifier) or clean(identifier, 128) != identifier:
            identifier = None
        index = index if type(index) is int and 0 <= index < 2**31 else None
        row = self._resolve(identifier, index)
        if row is None:
            return
        if notice is None:
            row["seen"] = True
        _merge(row, item, final)
        if notice in ("in_progress", "searching") and "start" not in row:
            row["start"] = monotonic()
        elif notice in TERMINAL and "end" not in row:
            row["end"] = monotonic()

    def event(self, kind, chunk):
        if kind.startswith("response.web_search_call."):
            status = kind.rsplit(".", 1)[1]
            self.observe(dict(id=chunk.get("item_id"), status=status), chunk.get("output_index"), notice=status)
        elif kind == "response.output_text.annotation.added":
            ref = chunk.get("annotation")
            if isinstance(ref, dict) and ref.get("type") in CITATION_TYPES:
                self.refs.append(ref)
        elif kind == "response.output_item.done" and isinstance(chunk.get("item"), dict):
            if chunk["item"].get("type") == "message":
                self.refs.extend(_annotations(chunk["item"]))

    def finish(self, output, message):
        for i, item in enumerate(output):
            if item["type"] == "web_search_call":
                self.observe(item, i, final=True)
            elif item["type"] == "message":
                self.refs.extend(_annotations(item))
        actions = []
        for row in self.rows:
            if not row.get("seen"):
                self.unlinked = True
                continue
            if "start" in row and row.get("end", -1) >= row["start"]:
                row["observed_ms"] = round((row["end"] - row["start"]) * 1000)
            actions.append(project(row))
        refs, count = links(self.refs)
        if not (actions or refs or self.unlinked or self.truncated):
            return
        trace = dict(version=1, actions=actions, unlinked=self.unlinked, truncated=self.truncated,
                     citations=refs, citations_count=count)
        if os.getenv("MINIAGENT_SEARCH_RECORD") != "0":
            message["native_search"] = trace
        message["search_notes"] = legacy_notes(trace)


def legacy_notes(trace):
    actions = trace["actions"]
    notes = []
    if actions or trace["unlinked"]:
        detail = "、".join(q for a in actions for q in a["queries"])[:512]
        notes.append("模型调用了厂商自带搜索" + (f" · {detail}" if detail else ""))
    refs, _ = links([*trace["citations"], *(s for a in actions for s in a["sources"])])
    return notes + ["来源 · " + (r["title"] + " " if r["title"] else "") + r["url"] for r in refs]


def _valid_links(items, count):
    return (isinstance(items, list) and type(count) is int and len(items) == min(count, MAX_LINKS)
            and all(isinstance(r, dict) and set(r) == {"title", "url"} and r["url"] and url(r["url"]) == r["url"]
                    and clean(r["title"], 160) == r["title"] for r in items))


def _valid_action(a):
    if not isinstance(a, dict) or set(a) != set(project({})):
        return False
    ms, idx, key = a["observed_ms"], a["output_index"], a["id"]
    if not (ms is None or type(ms) is int and 0 <= ms < 2**53):
        return False
    if idx is not None and not (type(idx) is int and 0 <= idx < 2**31):
        return False
    if key is not None and clean(key, 128) != key:
        return False
    return _valid_details(a)


def _valid_details(a):
    return (a["status"] in (*TERMINAL, "unknown") and a["action"] in ACTIONS
            and a["sources_state"] in STATES and a["queries_state"] in STATES
            and a["timing_basis"] in ("client_monotonic", None)
            and all(type(a[k]) is bool for k in ("conflict", "sources_truncated", "queries_truncated"))
            and url(a["target"]) == a["target"]
            and isinstance(a["queries"], list) and len(a["queries"]) <= 20
            and all(clean(q) == q for q in a["queries"])
            and _valid_links(a["sources"], 0 if a["sources_count"] is None else a["sources_count"]))


def validate(trace):
    if isinstance(trace, dict) and "source_request" in trace:
        trace = trace.copy()
        if trace.pop("source_request") not in tuple(REQUEST_LABELS):
            raise ValueError("Invalid native search request state")
    if not (isinstance(trace, dict) and set(trace) == {"version", "actions", "citations", "citations_count",
                                                       "unlinked", "truncated"} and trace["version"] == 1
            and type(trace["unlinked"]) is bool and type(trace["truncated"]) is bool
            and isinstance(trace["actions"], list) and len(trace["actions"]) <= MAX_ACTIONS
            and all(_valid_action(a) for a in trace["actions"])
            and _valid_links(trace["citations"], trace["citations_count"])):
        raise ValueError("Invalid native search metadata")


def _source_detail(action, request, safe):
    state = action["sources_state"]
    if state != "present":
        return {"empty": "来源列表为空", "invalid": "来源格式无法解析",
                "not_observed": REQUEST_LABELS.get(request, "未获取到来源元数据")}[state]
    info = f"{action['sources_count']} 个来源"
    if action["sources_truncated"]:
        info += f"（显示 {len(action['sources'])}）"
    hosts = list(dict.fromkeys(urlsplit(s["url"]).hostname for s in action["sources"]))
    preview = "、".join(hosts[:3])
    return info + " · " + safe(preview[:60]) + ("…" if len(preview) > 60 or len(hosts) > 3 else "")


def native_records(trace, safe, group):
    from .presentation import ToolRecord
    labels = {"open_page": "打开页面", "find_in_page": "页内查找", "search": "查询", "unknown": "动作未知"}
    for action in trace["actions"]:
        words = [safe(q) for q in action["queries"]]
        info = _source_detail(action, trace.get("source_request"), safe)
        if action["observed_ms"] is not None:
            info += f" · 客户端观察耗时 {action['observed_ms']/1000:.2f}s"
        result = dict(provider="native", native_label="Web search · 厂商 · " + labels[action["action"]],
                      native_detail=" · " + info, queries_used=words,
                      results=[{k: safe(v) for k, v in s.items()} for s in action["sources"]])
        if action["status"] != "unknown":
            result["ok"] = action["status"] == "completed"
        yield ToolRecord("web_search", {"query": " / ".join(words) or safe(action["target"])}, result, group=group)
    if trace["unlinked"] or trace["truncated"]:
        yield ToolRecord("web_search", {}, dict(provider="native", native_label="Web search · 厂商",
                         native_detail=" · 存在未关联或截断事件", results=[]), group=group)
    if trace["citations"]:
        detail = f" · {trace['citations_count']} 条"
        if trace["citations_count"] > len(trace["citations"]):
            detail += f"（显示 {len(trace['citations'])}）"
        yield ToolRecord("web_search", {}, dict(provider="native", native_label="回答引用",
                         native_detail=detail, citation_only=True,
                         results=[{k: safe(v) for k, v in s.items()} for s in trace["citations"]]), group=group)
