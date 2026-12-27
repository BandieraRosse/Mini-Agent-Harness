"""Optional read-only corpus tools; disabled by default unless RAG is opted in."""

from ..tools.registry import ToolRegistry, _schema
from . import CORPUS_TOOLS, knowledge

READ = CORPUS_TOOLS - {"search_corpus"}

_PAGE = {"offset": {"type": "integer", "minimum": 0, "maximum": 2147483647}}
_LIBRARY = {"corpus": {"type": "string", "description": "Exact library name from list_corpora"}}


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


class CorpusTools(ToolRegistry):
    rag_enabled = True
    has_corpus = False
    tool_schemas = ToolRegistry.tool_schemas + CORPUS_SCHEMAS
    parallel_safe = ToolRegistry.parallel_safe | READ

    def permitted(self, name):
        if not super().permitted(name):
            return False
        return name not in CORPUS_TOOLS or (self.has_corpus and bool((self.profile or {}).get("corpora", True)))

    def _allowed(self, name):
        # Keyword search is also available in read-only mode, but is not parallel safe.
        return self.permitted(name) if name == "search_corpus" else super()._allowed(name)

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
