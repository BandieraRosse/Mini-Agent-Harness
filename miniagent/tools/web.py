"""Public web tools. Only the fixed Exa endpoint receives credentials."""
import base64
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import quote, unquote, urljoin, urlsplit

from ..tool_errors import ToolError, tool_failure
from ..transport import APIError
from . import bing, search_quality

MAX_BYTES = 2 * 1024 * 1024
EXA = "https://api.exa.ai/search"
REQUEST_TIMEOUT = 15
PROXY_CONNECT_TIMEOUT = 8
PROXY_FALLBACK_STATUSES = {407, 502, 503, 504}
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_NUMERIC_LABEL = re.compile(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)")


class _ProxyFallback(Exception):
    """Signal that a proxied request failed and may safely fall back to direct."""


class _Spec(NamedTuple):
    url: str
    host: str
    port: int
    path: str
    headers: dict
    payload: dict | None


def _target(url):
    if len(url) > 4096 or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ToolError("Invalid URL.")
    parts = urlsplit(url)
    port = {"https": 443, "http": 80}.get(parts.scheme)
    if not port or not parts.hostname or parts.username is not None or parts.port not in (None, port):
        raise ToolError("Use a public HTTP(S) URL without credentials or a custom port.")
    host = parts.hostname.encode("idna").decode("ascii")
    if "%" in host or ("." not in host and ":" not in host) or host.rstrip(".").lower().endswith((".local", ".localhost")):
        raise ToolError("Local addresses are unavailable.", "WEB_DENIED")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if _NUMERIC_LABEL.fullmatch(host.rstrip(".").rsplit(".", 1)[-1]):
            raise ToolError("Only public internet addresses are allowed.", "WEB_DENIED")
    else:
        if not _public(str(ip)):
            raise ToolError("Only public internet addresses are allowed.", "WEB_DENIED")
    return parts, host, port


def _public(address):
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and (ip.sixtofour or ip.teredo or ip.is_site_local or ip.is_reserved):
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved and address != "168.63.129.16"


def _connect(address, timeout, source_address=None):
    # Connect to the checked numeric address, keeping the original Host and TLS name.
    deadline = time.monotonic() + timeout
    answers = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    if not answers or not all(_public(row[4][0]) for row in answers):
        raise ToolError("Only public internet addresses are allowed.", "WEB_DENIED")
    for family, kind, proto, _, target in answers:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(remaining)
            sock.connect(target)
            return sock
        except OSError:
            sock.close()
    raise OSError("Connection failed")


def _read(response, check, deadline):
    data = bytearray()
    while True:
        check()
        if time.monotonic() >= deadline:
            raise TimeoutError
        chunk = response.read1(65536)
        if not chunk:
            if response.length:
                raise ToolError("Incomplete web response.", "WEB_ERROR")
            return bytes(data)
        data.extend(chunk)
        if len(data) > MAX_BYTES:
            raise ToolError("Web response exceeds 2 MiB.", "WEB_ERROR")


def _request_path(parts):
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    return path


def _proxy_for(scheme, host):
    try:
        if urllib.request.proxy_bypass(host):
            return None
        proxies = urllib.request.getproxies()
    except OSError:
        return None
    raw = (proxies.get(scheme) or proxies.get("all") or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parts = urlsplit(raw)
        port = parts.port or 80
    except ValueError:
        return None
    if parts.scheme.lower() != "http" or not parts.hostname:
        return None
    auth = None
    if parts.username is not None:
        creds = f"{unquote(parts.username)}:{unquote(parts.password or '')}".encode("utf-8")
        auth = "Basic " + base64.b64encode(creds).decode("ascii")
    return parts.hostname, port, auth


def _check_proxy_dns(host, port):
    try:
        ipaddress.ip_address(host)
        return
    except ValueError:
        pass
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return
    for row in answers:
        addr = row[4][0]
        if not _public(addr) and ipaddress.ip_address(addr) not in _FAKE_IP_NET:
            raise ToolError("Only public internet addresses are allowed.", "WEB_DENIED")


def _web_error(exc, *, fallback=False):
    prefix = "Web request failed (proxy fallback to direct also failed)" if fallback else "Web request failed"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return ToolError(f"{prefix}: connection timed out.", "WEB_ERROR")
    if isinstance(exc, ssl.SSLError):
        return ToolError(f"{prefix}: TLS handshake or certificate error.", "WEB_ERROR")
    if isinstance(exc, socket.gaierror):
        return ToolError(f"{prefix}: DNS lookup failed.", "WEB_ERROR")
    if isinstance(exc, ConnectionRefusedError):
        return ToolError(f"{prefix}: connection refused.", "WEB_ERROR")
    return ToolError(f"{prefix}: network error.", "WEB_ERROR")


def _handle_response(response, url, payload, check, deadline):
    if not payload and response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
        return urljoin(url, response.getheader("Location")), None, None
    if response.status != 200:
        raise ToolError(f"HTTP {response.status}", "WEB_ERROR")
    data = _read(response, check, deadline)
    return None, response.headers.get_content_type(), data.decode("utf-8-sig", "replace")


def _proxy_connection(spec, proxy):
    proxy_host, proxy_port, auth = proxy
    if spec.port == 443:
        connection = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=PROXY_CONNECT_TIMEOUT)
        tunnel_headers = {"Proxy-Authorization": auth} if auth else None
        connection.set_tunnel(spec.host, spec.port, headers=tunnel_headers)
        return connection, spec.path, dict(spec.headers)
    connection = http.client.HTTPConnection(proxy_host, proxy_port, timeout=PROXY_CONNECT_TIMEOUT)
    authority = f"[{spec.host}]" if ":" in spec.host else spec.host
    req_headers = {"Host": authority, **spec.headers}
    if auth:
        req_headers["Proxy-Authorization"] = auth
    return connection, f"http://{authority}{spec.path}", req_headers


def _send_proxy(spec, check, proxy):
    _check_proxy_dns(spec.host, spec.port)
    check()
    connection, target, req_headers = _proxy_connection(spec, proxy)
    deadline = time.monotonic() + REQUEST_TIMEOUT
    sent = False
    try:
        connection.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
        sent = True
        body = json.dumps(spec.payload) if spec.payload else None
        connection.request("POST" if spec.payload else "GET", target, body, req_headers)
        with connection.getresponse() as response:
            if not spec.payload and response.status in PROXY_FALLBACK_STATUSES:
                raise _ProxyFallback()
            return _handle_response(response, spec.url, spec.payload, check, deadline)
    except (OSError, http.client.HTTPException) as exc:
        if not sent or spec.payload is None:
            raise _ProxyFallback() from None
        raise _web_error(exc) from None
    finally:
        connection.close()


def _send_direct(spec, check, *, fallback=False):
    kind = http.client.HTTPSConnection if spec.port == 443 else http.client.HTTPConnection
    connection = kind(spec.host, spec.port, timeout=REQUEST_TIMEOUT)
    connection._create_connection = _connect
    deadline = time.monotonic() + REQUEST_TIMEOUT
    try:
        body = json.dumps(spec.payload) if spec.payload else None
        connection.request("POST" if spec.payload else "GET", spec.path, body, spec.headers)
        with connection.getresponse() as response:
            return _handle_response(response, spec.url, spec.payload, check, deadline)
    except (OSError, http.client.HTTPException) as exc:
        raise _web_error(exc, fallback=fallback) from None
    finally:
        connection.close()


def _request(url, check, *, payload=None, key=None):
    parts, host, port = _target(url)
    headers = {"User-Agent": "MiniAgent/1.0"}
    if payload is not None:
        if url != EXA:
            raise ToolError("Invalid search endpoint.", "WEB_DENIED")
        headers.update({"Content-Type": "application/json", "x-api-key": key})
    spec = _Spec(url, host, port, _request_path(parts), headers, payload)
    proxy = _proxy_for(parts.scheme, host)
    fallback = False
    if proxy is not None:
        try:
            return _send_proxy(spec, check, proxy)
        except _ProxyFallback:
            check()
            fallback = True
    return _send_direct(spec, check, fallback=fallback)


class _Page(HTMLParser):
    hidden = {"script", "style", "noscript", "svg", "template"}
    blocks = {"p", "br", "div", "pre", "tr", "li", "section", "article", "blockquote",
              "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.link_budget = MAX_BYTES
        self.body, self.title = [], []
        self.dates = {}
        self.skip = self.link = None
        self.in_title = self.pre = False

    def handle_starttag(self, tag, attrs):
        if self.skip:
            return
        if tag == "meta":
            self._article_date(dict(attrs))
        elif tag in self.hidden:
            self.skip = tag
        elif tag == "title":
            self.in_title = True
        elif tag == "a":
            self.link = dict(attrs).get("href")
        elif tag in ("td", "th"):
            self.body.append("\t")
        elif tag in self.blocks:
            self.body.append("\n- " if tag == "li" else "\n")
            if tag == "pre":
                self.pre = True

    def _article_date(self, attrs):
        field = {"article:published_time": "published_date", "article:modified_time": "updated_date"}.get(
            attrs.get("property"))
        value = attrs.get("content") or ""
        if field and len(value) <= 40:
            try:
                self.dates[field] = datetime.fromisoformat(value.removesuffix("Z")).date().isoformat()
            except ValueError:
                return
            self.dates["date_source"] = "article_metadata"

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip:
                self.skip = None
            return
        if tag == "title":
            self.in_title = False
        elif tag == "pre":
            self.pre = False
        elif tag == "a" and self.link and self.link_budget > 0:
            try:
                link = urljoin(self.url, self.link)
            except ValueError:
                link = ""
            if link.startswith(("http://", "https://")):
                self.body.append(f" ({link})")
                self.link_budget -= len(link)
            self.link = None
        if tag in self.blocks:
            self.body.append("\n")

    def handle_data(self, data):
        if not self.skip:
            dest = self.title if self.in_title else self.body
            dest.append(data if self.pre else re.sub(r"\s+", " ", data))


def _extract(url, mime, text):
    if mime in ("text/html", "application/xhtml+xml"):
        page = _Page(url)
        page.feed(text)
        page.close()
        return "".join(page.title).strip()[:200], re.sub(r"\n{3,}", "\n\n", "".join(page.body)).strip(), page.dates
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        return "", text, {}
    raise ToolError("Expected HTML or text content.", "WEB_ERROR")


def _normalize(rows, domains):
    try:
        if not isinstance(rows, list):
            raise TypeError
        items = []
        for row in bing.restrict(rows, domains):
            if len(row["url"]) > 2048:
                continue
            item = dict(url=row["url"], title=str(row.get("title") or "")[:200],
                        snippet=" ".join(row.get("highlights") or [])[:500],
                        published_date=str(row.get("publishedDate") or "")[:32])
            if raw := row.get("pub_date"):
                item.update(search_result_date=bing.result_date(raw) or raw,
                            date_source="bing_rss_pubDate", date_confidence="low")
            items.append(item)
        return items
    except (KeyError, AttributeError, TypeError, ValueError, RecursionError):
        raise ToolError("Invalid search response.", "WEB_ERROR") from None


def _summary(provider, queries, rows, limit):
    results = []
    remaining = 6000
    for row in rows:
        if provider == "bing" and not row["relevance_score"]:
            continue
        remaining -= len(json.dumps(row, ensure_ascii=False))
        if remaining < 0:
            break
        results.append(row)
        if len(results) == limit:
            break
    relevance = search_quality.quality(rows[:limit])
    query_count = len(queries) if provider == 'google' else len(set(queries))
    return dict(ok=True, untrusted=True, provider=provider, quality=relevance, source_relevance=relevance,
                summary_available=False, sources_available=bool(results), query_count=query_count,
                queries_used=list(dict.fromkeys(queries)), request_count=1 if provider == 'google' else len(queries),
                total_candidates=len(rows), returned_count=len(results), results=results)


def _bing_summary(queries, rows, limit, domains):
    result = _summary("bing", queries, rows, limit)
    if any("search_result_date" in row for row in result["results"]):
        result["date_note"] = "search_result_date is a feed timestamp, not proof of publication. Check the page."
    if domains and result["quality"] != "good":
        sources = [{"url": "https://openai.com/news/"}, {"url": "https://www.anthropic.com/news"}]
        result["suggested_sources"] = [item["url"] for item in bing.restrict(sources, domains)]
        if result["suggested_sources"]:
            result["source_note"] = "suggested_sources are unvisited leads. Verify before citing."
    return result


def _site_filter(query, domains):
    # Only interpret one unquoted, standalone site operator. Preserve complex syntax.
    matches = list(re.finditer(r"(?i)(?<!\S)site:([a-z0-9.-]{1,253})(?!\S)", query))
    if len(matches) != 1 or query[:matches[0].start()].count('"') % 2:
        return query, domains
    match = matches[0]
    site = match[1].lower()
    if domains:
        narrower = [d for d in domains if ("." + d.lower()).endswith("." + site)]
        if any(("." + site).endswith("." + d.lower()) for d in domains):
            narrower = [site]
        if not narrower:
            raise ToolError("Conflicting site and domains filters.")
    else:
        narrower = [site]
    return (query[:match.start()] + query[match.end():]).strip() or site, narrower


def _retry_query(query, rows, domains):
    refined = search_quality.refine(query, rows)
    if refined and refined != query:
        return refined, False
    if domains and len(domains) == 1:
        return query, True
    return None


def _can_fallback(exc):
    return exc.code == "WEB_ERROR" and not str(exc).startswith(("HTTP 401", "HTTP 403", "HTTP 429", "Unexpected"))


def _format_google_result(data, query, domains, max_results, category, redact):
    rows = [{"url": src["url"], "title": src.get("title") or urlsplit(src["url"]).netloc, "highlights": []}
            for src in data.get("sources") or ()]
    items = _normalize(rows, domains)
    summary = redact(data.get("summary") or "").strip()[:4000]
    queries = data.get('queries') or []
    if (not data.get("searched") and not items) or (domains and not items):
        return None, bool(domains and data.get("searched")), queries
    ranked = search_quality.rank(query, items, category == "news")
    result = _summary("google", queries, ranked, max_results)
    _google_quality(result, query, summary, category)
    return result, False, queries


def _google_quality(result, query, summary, category):
    # Domain labels and opaque grounding URLs provide no article-level lexical evidence.
    titled = [r for r in result['results'] if not re.fullmatch(r'[\w.-]+\.[a-zA-Z]{2,}', r['title'])]
    relevance = search_quality.quality(titled) if titled or not result['results'] else 'unknown'
    result.update(source_relevance=relevance, quality=relevance)
    if summary:
        score = search_quality.summary_score(query, summary, category == 'news')
        result.update(summary=summary, summary_available=True, summary_relevance=score,
                      quality='good' if score >= .5 else 'low' if score else 'irrelevant')


class WebTools:
    search_enabled = False
    search_mode = None
    search_notice = staticmethod(lambda text: None)
    native_search_client = None
    exa_key = None

    def _authorize_web(self, detail):
        if self.redact(detail) != detail or "[REDACTED]" in detail:
            raise ToolError("Remove sensitive values before requesting.", "WEB_DENIED")
        if self.permission_mode() == "ask":
            try:
                allowed = self.approve("web", detail)
            except Exception:
                raise ToolError("Web approval failed.", "APPROVAL_FAILED") from None
            if not allowed:
                raise ToolError("Web request declined.", "APPROVAL_DENIED")
        self._check_cancelled()

    def _web_search(self, query, max_results=5, domains=None, category="auto"):
        if not query.strip() or len(query) > 512 or not query.isprintable():
            raise ToolError("Provide a printable query of 1–512 characters.")
        if domains is not None:
            if not 1 <= len(domains) <= 10 or not all(
                    isinstance(d, str) and re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", d) for d in domains):
                raise ToolError("Expected 1–10 domain names.")
        if self.redact(query) != query or "[REDACTED]" in query:
            raise ToolError("Remove sensitive values before requesting.", "WEB_DENIED")
        query, domains = _site_filter(query, domains)
        return self._search_engine(query, domains, max_results, category)

    def _provider_result(self, provider, search, args):
        started = time.monotonic()
        try:
            result = search(*args)
        except ToolError as exc:
            result = tool_failure(exc.code, self.redact(str(exc))[:2000], provider=provider)
        if result is not None:
            result['provider_ms'] = round((time.monotonic() - started) * 1000)
        return result

    def _search_engine(self, query, domains, max_results, category):
        args = query, domains, max_results, category
        prior = None
        if self.search_mode in ('auto', 'native') and self.native_search_client is not None:
            prior = self._provider_result('google', self._google_search, args)
            if prior is not None and not prior.get('fallback'):
                return prior
        if self.search_mode == "auto":
            self.search_notice("MiniAgent 回退到 Bing 搜索")
        if self.search_mode == "native":
            raise ToolError("当前仅允许厂商搜索。", "WEB_DENIED")
        if self.search_mode == "exa" and not self.exa_key:
            raise ToolError("请先在 /settings 配置 Exa 密钥。", "WEB_DENIED")
        if self.search_mode in ("auto", "bing") or not self.exa_key:
            result = self._provider_result('bing', self._bing_search, args)
            if prior:
                result['prior_search'] = prior
            return result
        return self._provider_result('exa', self._exa_search, args)

    def _google_search(self, query, domains, max_results, category):
        client = self.native_search_client() if self.native_search_client else None
        if client is None or not getattr(getattr(client, "config", None), "is_gemini", False):
            return None
        self._authorize_web(f"Google Search: {query}\nDomains: {', '.join(domains or []) or '*'} · Max: {max_results}")
        try:
            data = client.native_web_search(query, domains=domains, max_results=max_results, category=category)
        except APIError as exc:
            if self.search_mode == "native":
                raise ToolError(f"Google 原生搜索失败：{exc}", "WEB_ERROR") from None
            return dict(provider='google', ok=False, fallback=True, request_count=1)
        result, domain_empty, queries = _format_google_result(data or {}, query, domains, max_results, category, self.redact)
        if result is not None:
            return result
        if self.search_mode == "native":
            if domain_empty:
                return _summary("google", queries, [], max_results)
            raise ToolError("Google 原生搜索未返回检索结果。", "WEB_ERROR")
        return dict(provider='google', ok=True, fallback=True, quality='empty', request_count=1, query_count=len(queries))

    def _exa_search(self, query, domains, max_results, category):
        payload = dict(query=query, numResults=max_results, contents={"highlights": True})
        if domains:
            payload["includeDomains"] = domains
        self._authorize_web(f"Exa: {query}\nDomains: {', '.join(domains or []) or '*'} · Max: {max_results}")
        _, _, text = _request(EXA, self._check_cancelled, payload=payload, key=self.exa_key)
        try:
            rows = json.loads(text)["results"]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ToolError("Invalid Exa search response.", "WEB_ERROR") from None
        items = _normalize(rows, domains)
        ranked = search_quality.rank(query, items, category == "news")
        return _summary("exa", [query], ranked, max_results)

    def _bing_request(self, query, domains, rss, prefix, attempts):
        if prefix:
            url = bing.search_url("site:" + domains[0] + " " + query, None, rss)
        else:
            url = bing.search_url(query, domains, rss)
        while len(attempts) < 3:
            self._authorize_web(f"Bing {'RSS' if rss else 'HTML'}: {query}\nGET {url}")
            attempts.append(query)
            redirect, _, text = _request(url, self._check_cancelled)
            if not redirect:
                return bing.parse(text, rss, domains)
            parts, host, _ = _target(redirect)
            if parts.scheme != 'https' or host not in {'cn.bing.com', 'www.bing.com', 'bing.com'} or parts.path != '/search':
                raise ToolError('Unexpected Bing redirect outside HTTPS search endpoints.', 'WEB_ERROR')
            url = redirect
        raise ToolError('Unexpected Bing redirect: request budget exhausted.', 'WEB_ERROR')

    def _bing_search(self, query, domains, limit, category):
        queries, rows = [], []
        current = query
        prefix = False
        parsed = False
        formats = [True, False]
        while formats and len(queries) < 3:
            rss = formats.pop(0)
            try:
                batch = self._bing_request(current, domains, rss, prefix, queries)
            except ToolError as exc:
                if not _can_fallback(exc):
                    raise
                if (not rss or len(queries) >= 3) and not parsed:
                    raise
                batch = None
            if batch is not None:
                parsed = True
                rows = search_quality.rank(query, rows + _normalize(batch, None), category == "news")
                if search_quality.quality(rows[:limit]) == "good":
                    break
            if len(queries) == 1 and parsed:
                retry = _retry_query(query, rows, domains)
                if retry:
                    current, prefix = retry
                    formats.insert(0, True)
        return _bing_summary(queries, rows, limit, domains)

    def _web_fetch(self, url, offset=0, limit=8000):
        for _ in range(4):
            _target(url)
            self._authorize_web(f"GET {url}")
            redirect, mime, text = _request(url, self._check_cancelled)
            if not redirect:
                break
            url = redirect
        else:
            raise ToolError("Too many redirects.", "WEB_ERROR")
        title, body, dates = _extract(url, mime, text)
        body = self.redact(body)
        if offset > len(body):
            raise ToolError("Offset exceeds page length.", "INVALID_OFFSET")
        end = min(offset + limit, len(body))
        return dict(ok=True, untrusted=True, url=url, title=title, content=body[offset:end],
                    next_offset=end, truncated=end < len(body), total_chars=len(body), **dates)
