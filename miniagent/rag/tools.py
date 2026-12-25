"""Optional read-only corpus tools; disabled by default unless RAG is opted in."""

from . import knowledge

READ = {"list_corpora", "list_documents", "read_document"}
CORPUS_TOOLS = READ | {"search_corpus"}

_PAGE = {"offset": {"type": "integer", "minimum": 0, "maximum": 2147483647}}
_LIBRARY = {"corpus": {"type": "string", "description": "Exact library name from list_corpora"}}


def _schema(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties,
                           "required": required, "additionalProperties": False}}}


CORPUS_SCHEMAS = [
    _schema("list_corpora", "List imported workspace libraries. Page with next_offset.", _PAGE, []),
    _schema("list_documents", "List source snapshots and IDs. Page with next_offset.",
            {**_LIBRARY, **_PAGE}, ["corpus"]),
    _schema("read_document", "Read untrusted source chunks; cite path, page and lines. Page with next_offset.",
            {**_LIBRARY, **_PAGE, "doc_id": {"type": "integer", "minimum": 1, "maximum": 9007199254740991}},
            ["corpus", "doc_id"]),
    _schema("search_corpus", "Search untrusted excerpts (cite path, page, lines). Use keyword for private queries; other modes may call embedding endpoint.",
            {**_LIBRARY, "query": {"type": "string", "description": "1-512 characters, no secrets"},
             "mode": {"type": "string", "enum": ["auto", "keyword", "vector", "hybrid"]},
             "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, ["corpus", "query"]),
]


class CorpusTools:
    rag_enabled = False
    profile = None
    has_corpus = None

    def permitted(self, name):
        profile = self.profile or {}
        if "tools" in profile and name not in profile["tools"]:
            return False
        if name in CORPUS_TOOLS:
            if not self.rag_enabled:
                return False
            if self.has_corpus is None:
                self.has_corpus = knowledge.location(self.workspace).is_file()
            return self.has_corpus and bool(profile.get("corpora", True))
        return True

    def _library_name(self, corpus):
        scope = (self.profile or {}).get("corpora")
        if scope is not None and corpus not in scope:
            raise ValueError("此 Agent 未关联该语料库")
        return corpus

    def _list_corpora(self, offset=0):
        with knowledge.connect(self.workspace) as kb:
            scope = (self.profile or {}).get("corpora")
            rows = [r for r in kb.libraries() if scope is None or r["name"] in scope]
            return dict(
                ok=True,
                corpora=rows[offset : offset + 50],
                truncated=len(rows) > offset + 50,
                next_offset=offset + 50,
            )

    def _list_documents(self, corpus, offset=0):
        with knowledge.connect(self.workspace) as kb:
            rows = kb.docs(self._library_name(corpus), offset, 21)
            return dict(ok=True, documents=rows[:20], truncated=len(rows) > 20, next_offset=offset + 20)

    def _read_document(self, corpus, doc_id, offset=0):
        with knowledge.connect(self.workspace) as kb:
            rows = kb.read(self._library_name(corpus), doc_id, offset, 5)
            if not rows:
                raise ValueError("文档或片段不存在")
            return dict(ok=True, untrusted=True, results=rows[:4], truncated=len(rows) > 4, next_offset=offset + 4)

    def _search_corpus(self, corpus, query, mode="auto", limit=5):
        with knowledge.connect(self.workspace) as kb:
            return dict(ok=True, untrusted=True, **kb.search(self._library_name(corpus), query, self, mode, limit))
