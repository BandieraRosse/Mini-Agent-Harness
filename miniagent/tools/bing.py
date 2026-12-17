"""Keyless Bing search using RSS and a bounded HTML fallback."""
import re
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree

from ..tool_errors import ToolError


def search_url(query, domains, rss):
    if domains:
        query += " (" + " OR ".join("site:" + domain for domain in domains) + ")"
    return "https://cn.bing.com/search?" + urlencode({"format": "rss", "q": query} if rss else {"q": query})


def result_date(raw):
    # Localized feeds use e.g. "周四, 17 12月 2026 11:01:00 GMT".
    value = raw.rsplit(",", 1)[-1].strip()
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    for number, month in enumerate(months, 1):
        value = value.replace(f" {number}月 ", f" {month} ")
    try:
        return parsedate_to_datetime(value).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return ""


def _rss(text):
    if "<!DOCTYPE" in text:
        return None
    try:
        channel = ElementTree.fromstring(text).find("./channel")
    except ElementTree.ParseError:
        return None
    if channel is None:
        return None
    rows = [dict(url=item.findtext("link") or "", title=item.findtext("title"),
                 pub_date=(item.findtext("pubDate") or "")[:100],
                 highlights=[item.findtext("description") or ""]) for item in channel.findall("item")]
    if rows and not any(row["url"].startswith(("http://", "https://")) for row in rows):
        return None
    return rows


class _Results(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = self.field = None
        self.empty = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class") or ""
        if tag == "li":
            self.empty |= "b_no" in classes.split()
            self.row = dict(url="", title=[], snippet=[]) if "b_algo" in classes.split() else None
            self.field = None
        elif self.row and tag in ("h2", "p"):
            self.field = "title" if tag == "h2" else "snippet"
        elif self.field == "title" and tag == "a":
            self.row["url"] = attrs.get("href") or ""

    def handle_data(self, data):
        if self.field:
            self.row[self.field].append(data)

    def handle_endtag(self, tag):
        if tag in ("h2", "p", "li"):
            self.field = None
        if tag == "li" and self.row:
            if self.row["url"].startswith(("https://", "http://")):
                self.rows.append(dict(url=self.row["url"], title="".join(self.row["title"]).strip(),
                                      highlights=["".join(self.row["snippet"]).strip()]))
            self.row = None


def parse(text, rss, domains):
    if re.search(r'(?i)(?:id=["\x27](?:b_captcha|b_challenge|captcha)|<title>[^<]*(?:captcha|验证码|人机验证))', text):
        raise ToolError("Bing requires verification.", "WEB_DENIED")
    if rss:
        rows = _rss(text)
        if rows is None:
            return None
    else:
        parser = _Results()
        parser.feed(text)
        parser.close()
        rows = parser.rows
        if not rows and not parser.empty:
            raise ToolError("Unrecognized Bing search response.", "WEB_ERROR")
    return restrict(rows, domains)


def restrict(rows, domains):
    suffixes = tuple("." + domain.lower() for domain in domains or [])
    return [row for row in rows if _matches(row["url"], suffixes)]


def _matches(url, suffixes):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        return bool(parts.scheme in ("http", "https") and host and parts.username is None
                    and not re.search(r"[\\\s]", url)
                    and (not suffixes or ("." + host).endswith(suffixes)))
    except ValueError:
        return False
