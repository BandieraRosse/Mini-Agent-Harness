"""Local source extraction and citation-preserving exports."""

import hashlib
import json
from html import escape
from html.parser import HTMLParser
from io import BytesIO
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

FORMATS = set(
    "md markdown txt rst py c cpp h hpp js ts jsx tsx go rs java yaml yml toml csv json jsonl html htm pdf docx tex css sql sh".split()
)
MAX_BYTES = 16 << 20


class Article(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template"):
            self.hidden += 1
        elif tag in ("p", "div", "br", "li", "tr", "h1", "h2", "h3"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _docx(data):
    try:
        with ZipFile(BytesIO(data)) as doc:
            info = doc.getinfo("word/document.xml")
            if info.file_size > MAX_BYTES:
                raise ValueError("DOCX XML 过大")
            xml = doc.read(info)
        if b"<!DOCTYPE" in xml or b"\0" in xml:
            raise ValueError("不支持此 XML 编码或 DTD")
        root = ET.fromstring(xml)
    except (KeyError, BadZipFile, ET.ParseError, RuntimeError) as exc:
        raise ValueError("无法解析 DOCX") from exc
    return "\n".join("".join(t.text or "" for t in p.iterfind(".//{*}t")) for p in root.iterfind(".//{*}p"))


def pages(data, suffix):
    if suffix == "pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise ValueError("PDF 需要可选依赖 pypdf") from None
        try:
            for page in PdfReader(BytesIO(data)).pages:
                yield page.extract_text() or ""
        except Exception as exc:
            raise ValueError("无法解析 PDF") from exc
    elif suffix == "docx":
        yield _docx(data)
    else:
        text = data.decode("utf-8-sig")
        if suffix in ("html", "htm"):
            article = Article()
            article.feed(text)
            article.close()
            text = "".join(article.parts)
        yield text


def chunks(text):
    start, section, block = 1, "", ""
    for line, value in enumerate(text.splitlines(keepends=True), 1):
        heading = re.match(r"^#{1,6}\s+(.+)", value)
        if block and (heading or len(block) + len(value) > 1200):
            yield start, line - 1, section, block
            block = ""
        if heading:
            section = heading[1].strip()[:160]
        if not block:
            start = line
        while len(value) > 1200:
            yield line, line, section, value[:1200]
            value = value[1200:]
        block += value
    if block:
        yield start, line, section, block


def extract(path, redact):
    suffix = path.suffix.lower()[1:]
    if suffix not in FORMATS or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("仅支持 16 MiB 以内的文档和代码")
    data = path.read_bytes()
    rows, size = [], 0
    for page, text in enumerate(pages(data, suffix), 1):
        size += len(text)
        if size > 4_000_000 or "\0" in text or page > 2000:
            raise ValueError("提取内容过大或包含二进制数据")
        rows.extend((page, *chunk) for chunk in chunks(redact(text)))
        if len(rows) > 10000:
            raise ValueError("分块过多，请拆分文档")
    if not any(r[-1].strip() for r in rows):
        raise ValueError("没有可提取的文本")
    return hashlib.sha256(data).hexdigest(), rows


def citation(row):
    return f"{row['path']} · p.{row['page']} · L{row['first']}-{row['last']} · {row['sha'][:10]}"


def export_docx(lines):
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as doc:
        doc.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        doc.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        )
        body = "".join(
            '<w:p><w:r><w:t xml:space="preserve">' + escape(line) + "</w:t></w:r></w:p>" for line in lines
        )
        doc.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            + body
            + "</w:body></w:document>",
        )
    return out.getvalue()


def report(title, hits, suffix):
    if not hits:
        raise ValueError("没有匹配片段")
    lines = [title, ""]
    for i, row in enumerate(hits, 1):
        lines.extend([f"[{i}] {citation(row)}", *row["text"].splitlines(), ""])
    return render(lines, suffix)


def sources_for(turn):
    sources = {}
    calls = set()
    for msg in turn:
        if msg["role"] == "assistant":
            calls.update(
                c["id"]
                for c in msg.get("tool_calls") or []
                if c["function"]["name"] in ("read_document", "search_corpus")
            )
        if msg["role"] == "tool" and msg.get("tool_call_id") in calls:
            for row in json.loads(msg["content"]).get("results", []):
                sources[citation(row)] = None
    return sources


def published(session, suffix):
    if session.data["status"] != "complete" or not session.messages:
        raise ValueError("请先让 Agent 基于语料完成回答")
    start = (session.data.get("active_turn") or {}).get("start", 0)
    turn = session.messages[start:]
    sources = sources_for(turn)
    if not sources or turn[-1]["role"] != "assistant" or not turn[-1].get("content"):
        raise ValueError("上一回合缺少语料检索结果或正文")
    body = turn[-1]["content"]
    refs = [f"[{i}] {source}" for i, source in enumerate(sources, 1)]
    if suffix == ".md":
        return (body + "\n\n## 本轮检索来源\n\n" + "\n\n".join(map(escape, refs)) + "\n").encode()
    return render([*body.splitlines(), "", "本轮检索来源", *refs], suffix)


def render(lines, suffix):
    if suffix == ".docx":
        return export_docx(lines)
    if suffix == ".tex":
        special = {"\\": r"\textbackslash{}", "^": r"\textasciicircum{}", "~": r"\textasciitilde{}"}
        body = re.sub(r"[\\#$%&_{}^~]", lambda m: special.get(m[0], "\\" + m[0]), "\n\n".join(lines))
        return ("\\documentclass{ctexart}\n\\begin{document}\n" + body + "\n\\end{document}\n").encode()
    if suffix != ".md":
        raise ValueError("输出格式为 .md / .docx / .tex")
    return ("# " + escape(lines[0]) + "\n\n" + "\n".join("    " + line for line in lines[1:])).encode()
