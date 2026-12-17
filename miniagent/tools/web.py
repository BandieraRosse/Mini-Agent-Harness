"""Public web tools. Only the fixed Exa endpoint receives credentials."""
import http.client
import ipaddress
import json
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

from ..tool_errors import ToolError
from . import bing

MAX_BYTES = 2 * 1024 * 1024
EXA = "https://api.exa.ai/search"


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


def _request(url, check, *, payload=None, key=None):
    parts, host, port = _target(url)
    kind = http.client.HTTPSConnection if port == 443 else http.client.HTTPConnection
    connection = kind(host, port, timeout=15)
    connection._create_connection = _connect
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += "?" + quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    headers = {"User-Agent": "MiniAgent/1.0"}
    if payload is not None:
        if url != EXA:
            raise ToolError("Invalid search endpoint.", "WEB_DENIED")
        headers.update({"Content-Type": "application/json", "x-api-key": key})
    deadline = time.monotonic() + 15
    try:
        connection.request("POST" if payload else "GET", path, json.dumps(payload) if payload else None, headers)
        with connection.getresponse() as response:
            if not payload and response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                return urljoin(url, response.getheader("Location")), None, None
            if response.status != 200:
                raise ToolError(f"HTTP {response.status}", "WEB_ERROR")
            data = _read(response, check, deadline)
            return None, response.headers.get_content_type(), data.decode("utf-8-sig", "replace")
    except (OSError, http.client.HTTPException):
        raise ToolError("Web request failed or timed out.", "WEB_ERROR") from None
    finally:
        connection.close()


class _Page(HTMLParser):
    hidden = {"script", "style", "noscript", "svg", "template"}
    blocks = {"p", "br", "div", "pre", "tr", "li", "section", "article", "blockquote",
              "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.link_budget = MAX_BYTES
        self.body, self.title = [], []
        self.skip = self.link = None
        self.in_title = self.pre = False

    def handle_starttag(self, tag, attrs):
        if self.skip:
            return
        if tag in self.hidden:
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
        return "".join(page.title).strip()[:200], re.sub(r"\n{3,}", "\n\n", "".join(page.body)).strip()
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        return "", text
    raise ToolError("Expected HTML or text content.", "WEB_ERROR")


def _results(rows, limit):
    try:
        if not isinstance(rows, list):
            raise TypeError
        results = []
        remaining = 6000
        seen = set()
        for row in rows:
            if len(results) == limit:
                break
            url = row["url"]
            key = url.partition("#")[0]
            if key in seen:
                continue
            seen.add(key)
            if not url.startswith(("https://", "http://")) or len(url) > 2048:
                continue
            item = dict(url=url, title=str(row.get("title") or "")[:200],
                        snippet=" ".join(row.get("highlights") or [])[:500],
                        published_date=str(row.get("publishedDate") or "")[:32])
            remaining -= len(json.dumps(item, ensure_ascii=False))
            if remaining < 0:
                break
            results.append(item)
        return results
    except (KeyError, AttributeError, TypeError, ValueError, RecursionError):
        raise ToolError("Invalid search response.", "WEB_ERROR") from None


class WebTools:
    search_enabled = False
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

    def _web_search(self, query, max_results=5, domains=None):
        if not query.strip() or len(query) > 512 or not query.isprintable():
            raise ToolError("Provide a printable query of 1–512 characters.")
        payload = dict(query=query, numResults=max_results, contents={"highlights": True})
        if domains is not None:
            if not 1 <= len(domains) <= 10 or not all(
                    isinstance(d, str) and re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", d) for d in domains):
                raise ToolError("Expected 1–10 domain names.")
            payload["includeDomains"] = domains
        if not self.exa_key:
            rows = self._bing_search(query, domains)
            if refined := bing.refine(query, rows):
                rows.extend(self._bing_search(refined, domains, retry=True))
            rows = bing.rank(query, rows)
            return dict(ok=True, untrusted=True, results=_results(rows, max_results))
        self._authorize_web(f"Exa: {query}\nDomains: {', '.join(domains or []) or '*'} · Max: {max_results}")
        _, _, text = _request(EXA, self._check_cancelled, payload=payload, key=self.exa_key)
        try:
            rows = json.loads(text)["results"]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ToolError("Invalid Exa search response.", "WEB_ERROR") from None
        return dict(ok=True, untrusted=True, results=_results(rows, max_results))

    def _bing_search(self, query, domains, *, retry=False):
        formats = (True,) if retry else (True, False)
        for rss in formats:
            url = bing.search_url(query, domains, rss)
            self._authorize_web(f"Bing {'RSS' if rss else 'HTML'}: {query}\nGET {url}")
            try:
                redirect, _, text = _request(url, self._check_cancelled)
            except ToolError as exc:
                if rss and exc.code == "WEB_ERROR" and not str(exc).startswith(("HTTP 401", "HTTP 403", "HTTP 429")):
                    continue
                raise
            if redirect:
                if retry:
                    return []
                raise ToolError("Unexpected Bing redirect.", "WEB_ERROR")
            rows = bing.parse(text, rss, domains)
            if rows is not None:
                return rows
        return []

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
        title, body = _extract(url, mime, text)
        body = self.redact(body)
        if offset > len(body):
            raise ToolError("Offset exceeds page length.", "INVALID_OFFSET")
        end = min(offset + limit, len(body))
        return dict(ok=True, untrusted=True, url=url, title=title, content=body[offset:end],
                    next_offset=end, truncated=end < len(body), total_chars=len(body))
