"""Local, lexical search signals. Scores describe topic overlap, never truth or freshness."""
import re
from urllib.parse import urlsplit

_SPLIT = re.compile(r"(如何|解决|最新|最近|今天|本周|新闻|大模型|模型|发布|公告|更新|上线|文档|安装|价格|教程)")
_FILLER = {"如何", "解决", "最新", "最近", "今天", "本周", "新闻", "latest", "recent", "news", "the", "of", "and"}
_MODEL = {"大模型", "模型", "model", "models", "llm"}
_RELEASE = {"发布", "公告", "上线", "release", "releases", "launch", "launched"}
_GENERIC = _MODEL | _RELEASE | {"documentation", "docs", "文档", "更新", "updates", "update"}
_OFFICIAL = {"openai": "openai.com", "claude": "anthropic.com", "deepseek": "deepseek.com",
             "python": "python.org", "gemini": "google.dev"}


def _terms(query):
    words = re.findall(r'[^\W_]+(?:[.+#_-]+[^\W_]+)*[+#]*', _SPLIT.sub(r" \1 ", query.casefold()))
    core = [w for w in words if w not in _FILLER and not re.fullmatch("20[0-9]{2}", w)]
    return list(dict.fromkeys(core or words))


def _matches(term, text):
    if term in _MODEL:
        return bool(re.search(r"模型|\b(?:models?|llms?)\b", text))
    if term in _RELEASE:
        return bool(re.search(r"发布|上线|推出|公告|\b(?:releases?|released|launch(?:ed)?|introducing)\b", text))
    if term.isascii():
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text))
    if term in text:
        return True
    if len(term) >= 4 and re.fullmatch(r"[\u3400-\u9fff]+", term):
        return sum(term[i:i+2] in text for i in range(len(term) - 1)) >= len(term) // 2
    return False


def _discovery(terms):
    return "大模型" in terms and len(set(terms).intersection(_OFFICIAL)) >= 2


def _model_query(terms, words):
    entities = [w for w in terms if w not in _GENERIC]
    if _discovery(terms) or not entities:
        return "大模型发布"
    if len(entities) == 1:
        entity = next((w for w in words if w.casefold() == entities[0]), entities[0])
        return entity + " 新模型"
    return None


def refine(query, rows):
    words = query.split()
    if not all(w.isalnum() and w not in {"AND", "OR", "NOT"} for w in words):
        return None
    terms = _terms(query)
    if _MODEL.intersection(terms) and (_RELEASE.intersection(terms) or "新闻" in query):
        return _model_query(terms, words)
    compact = "".join(terms)
    if re.fullmatch(r"[\u3400-\u9fff]+", compact) and compact != query:
        return compact
    content = " ".join(row["title"] + " " + row["snippet"] for row in rows).casefold()
    for i, word in enumerate(words[1:-1], 1):
        if len(word) >= 2 and not _matches(word.casefold(), content):
            return " ".join([word, *words[:i], *words[i + 1:]])
    return None


def _field_score(term, title, snippet, url):
    if _matches(term, title):
        return 1
    if _matches(term, snippet):
        return .75
    if _matches(term, url):
        return .35
    return 0


def _news_weight(hits, path, title):
    if _MODEL.intersection(hits):
        if not any(hits[t] for t in _MODEL.intersection(hits)):
            return 0
        if _RELEASE.intersection(hits) and not any(hits[t] for t in _RELEASE.intersection(hits)):
            return 0
    if path is not None and (not path.strip("/") or re.search("百科|注册|登录|价格|pricing|login|sign up", title)):
        return .45
    return 1


def _score(row, terms, news):
    title, snippet, url = (row[key].casefold() for key in ("title", "snippet", "url"))
    parts = urlsplit(url)
    host = "." + (parts.hostname or "")
    hits = {term: _field_score(term, title, snippet, url) for term in terms}
    entities = hits.keys() - _GENERIC
    coverage = sum(bool(hits[t]) for t in entities)
    if entities and not coverage:
        return 0
    score = .95 * sum(hits.values()) / max(1, len(hits))
    if news:
        score *= _news_weight(hits, parts.path if url else None, title)
    if score and any(host.endswith("." + domain) for t, domain in _OFFICIAL.items() if t in terms):
        score += .08
    # "Python documentation" alone misses the subject of "Python asyncio documentation".
    if coverage < len(entities) and "or" not in terms:
        score = min(score, .49)
    return round(min(1, score), 3)


def summary_score(query, summary, news=False):
    """Score the text alone without inventing a page URL, title or host signal."""
    row = dict(title='', snippet=summary, url='')
    return rank(query, [row], news)[0]['relevance_score']


def rank(query, rows, news=False):
    terms = _terms(query)
    news = news or bool(_RELEASE.intersection(terms) or re.search(r"新闻|\bnews\b", query, re.I))
    # A list of brands in a broad discovery query represents alternatives.
    if news and _discovery(terms):
        terms = [t for t in terms if t in _GENERIC]
    phrase = re.fullmatch(r'"(.+)"', query.strip())
    unique = {}
    for row in rows:
        score = _score(row, terms, news)
        if phrase and phrase[1].casefold() not in (row["title"] + " " + row["snippet"]).casefold():
            score *= .25
        key = row["url"].partition("#")[0]
        if key not in unique or unique[key]["relevance_score"] < score:
            unique[key] = dict(row, relevance_score=score)
    return sorted(unique.values(), key=lambda row: row["relevance_score"], reverse=True)


def quality(rows):
    if not rows:
        return "empty"
    relevant = sum(row["relevance_score"] >= .5 for row in rows)
    if not relevant:
        return "irrelevant"
    return "good" if relevant / len(rows) >= .4 else "low"
