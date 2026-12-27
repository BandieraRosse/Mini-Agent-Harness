"""Workspace-local corpus snapshots, text index and per-model vectors."""

from contextlib import contextmanager, closing
import heapq
import json
import re
import sqlite3

from .. import storage

DDL = """
CREATE TABLE IF NOT EXISTS library(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS doc(
 id INTEGER PRIMARY KEY AUTOINCREMENT, corpus TEXT REFERENCES library(name) ON UPDATE CASCADE ON DELETE CASCADE,
 path TEXT, sha TEXT, updated TEXT DEFAULT CURRENT_TIMESTAMP, chars INTEGER, UNIQUE(corpus,path));
CREATE TABLE IF NOT EXISTS chunk(
 id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER REFERENCES doc(id) ON DELETE CASCADE,
 page INTEGER, first INTEGER, last INTEGER, section TEXT, text TEXT, tokens TEXT);
CREATE INDEX IF NOT EXISTS by_doc ON chunk(doc_id);
CREATE TABLE IF NOT EXISTS vector(
 chunk_id INTEGER REFERENCES chunk(id) ON DELETE CASCADE, model TEXT, data BLOB, PRIMARY KEY(model,chunk_id));
CREATE TABLE IF NOT EXISTS setting(kind TEXT,name TEXT,value TEXT,PRIMARY KEY(kind,name));
"""
ROWS = """SELECT chunk.id,doc_id,corpus,path,sha,page,first,last,section,text
          FROM chunk JOIN doc ON doc.id=doc_id """
NAMES = re.compile(r"[\w.-]{1,64}")


def valid(name):
    if not NAMES.fullmatch(name) or name in (".", ".."):
        raise ValueError("名称须为 1–64 个文字、数字、点、下划线或短横线")
    return name


def location(workspace):
    return storage.checked(storage.workspace_root(workspace) / "knowledge.sqlite3")


def terms(text, *, query=False):
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9_]+", text.casefold()):
        if word[0] >= "\u3400":
            if not query or len(word) == 1:
                yield from word
            yield from (word[i : i + 2] for i in range(len(word) - 1))
        else:
            yield word


@contextmanager
def connect(workspace, write=False):
    try:
        if write:
            storage.ensure_workspace(workspace)
        path = location(workspace)
        uri = path.as_uri() + ("?mode=rwc" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                db.executescript(DDL)
                if db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
                    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS idx USING fts5(tokens)")
                db.execute("BEGIN IMMEDIATE")
            yield Library(db)
    except sqlite3.Error as exc:
        raise ValueError(f"知识库操作失败，检查名称、索引或数据库占用情况 ({type(exc).__name__})") from None


class Library:
    def __init__(self, db):
        self.db = db
        self.fts = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='idx'").fetchone())

    def configs(self, kind):
        return {
            k: json.loads(v)
            for k, v in self.db.execute("SELECT name,value FROM setting WHERE kind=? ORDER BY name", (kind,))
        }

    def save(self, kind, name, value):
        self.db.execute(
            "INSERT OR REPLACE INTO setting VALUES(?,?,?)",
            (kind, valid(name), json.dumps(value, ensure_ascii=False)),
        )

    def forget(self, kind, name):
        self.db.execute("DELETE FROM setting WHERE kind=? AND name=?", (kind, name))

    def libraries(self):
        return [
            dict(r)
            for r in self.db.execute(
                """SELECT name,count(doc.id) documents,coalesce(sum(chars),0) chars FROM library
               LEFT JOIN doc ON name=corpus GROUP BY name ORDER BY name"""
            )
        ]

    def require(self, name):
        if not self.db.execute("SELECT 1 FROM library WHERE name=?", (name,)).fetchone():
            raise ValueError("语料库不存在")
        return name

    def create(self, name):
        self.db.execute("INSERT INTO library VALUES(?)", (valid(name),))

    def rename(self, name, target):
        self.db.execute("UPDATE library SET name=? WHERE name=?", (valid(target), self.require(name)))

    def docs(self, name, offset=0, limit=50):
        return [
            dict(r)
            for r in self.db.execute(
                """SELECT doc.id,path,updated,sha,chars,count(chunk.id) chunks FROM doc JOIN chunk ON doc.id=doc_id
               WHERE corpus=? GROUP BY doc.id ORDER BY doc.id LIMIT ? OFFSET ?""",
                (self.require(name), limit, offset),
            )
        ]

    def remove(self, name, doc_id=None):
        args = (self.require(name), doc_id, doc_id)
        cond = "corpus=? AND (? IS NULL OR id=?)"
        if self.fts:
            self.db.execute(
                f"DELETE FROM idx WHERE rowid IN (SELECT id FROM chunk WHERE doc_id IN (SELECT id FROM doc WHERE {cond}))",
                args,
            )
        count = self.db.execute(f"DELETE FROM doc WHERE {cond}", args).rowcount
        if doc_id is None:
            self.db.execute("DELETE FROM library WHERE name=?", (name,))
        elif not count:
            raise ValueError("文档不存在")

    def import_file(self, name, path, tools):
        from . import documents
        relative = path.relative_to(tools.workspace).as_posix()
        sha, rows = documents.extract(path, tools.redact)
        prev = self.db.execute(
            "SELECT id,sha FROM doc WHERE corpus=? AND path=?", (self.require(name), relative)
        ).fetchone()
        if prev and prev["sha"] == sha:
            return "unchanged"
        if prev:
            self.remove(name, prev["id"])
        doc = self.db.execute(
            "INSERT INTO doc(corpus,path,sha,chars) VALUES(?,?,?,?)",
            (name, relative, sha, sum(len(r[-1]) for r in rows)),
        ).lastrowid
        for row in rows:
            tokens = " ".join(terms(row[-1]))
            key = self.db.execute(
                "INSERT INTO chunk(doc_id,page,first,last,section,text,tokens) VALUES(?,?,?,?,?,?,?)",
                (doc, *row, tokens),
            ).lastrowid
            if self.fts:
                self.db.execute("INSERT INTO idx(rowid,tokens) VALUES(?,?)", (key, tokens))
        return "updated" if prev else "added"

    def read(self, name, doc_id, offset=0, limit=4):
        return [
            dict(row)
            for row in self.db.execute(
                ROWS + "WHERE corpus=? AND doc_id=? ORDER BY chunk.id LIMIT ? OFFSET ?",
                (name, doc_id, limit, offset),
            )
        ]

    def keyword(self, name, query):
        words = list(dict.fromkeys(terms(query, query=True)))[:100]
        if not words:
            return []
        if self.fts:
            expr = " OR ".join(f'"{w}"' for w in words)
            rows = self.db.execute(
                """SELECT chunk.id,section,text FROM idx JOIN chunk ON chunk.id=idx.rowid
                   JOIN doc ON doc.id=doc_id WHERE idx MATCH ? AND corpus=?
                   ORDER BY bm25(idx),chunk.id LIMIT 80""",
                (expr, name),
            )
            # Preserve BM25 order within each tier. Prefer the section opening over passing mentions.
            phrase = query.strip().casefold()

            def priority(row):
                heading = row["section"].casefold()
                opening = row["text"].startswith("#")
                return (
                    heading == phrase and opening,
                    opening and len(heading) >= 2 and heading in phrase,
                    phrase in row["text"].casefold(),
                )

            return [row["id"] for row in sorted(rows, key=priority, reverse=True)]
        rows = self.db.execute(
            "SELECT chunk.id,tokens FROM chunk JOIN doc ON doc.id=doc_id WHERE corpus=?", (name,)
        )
        scores = ((len(set(words).intersection(t.split())), k) for k, t in rows)
        return [key for score, key in heapq.nlargest(80, scores) if score]

    def status(self, name):
        sql = """SELECT model,count(*) AS indexed_chunks,length(data)/4 dimensions FROM vector
                 JOIN chunk ON chunk.id=chunk_id JOIN doc ON doc.id=doc_id WHERE corpus=? GROUP BY model"""
        total = self.db.execute(
            "SELECT count(*) FROM chunk JOIN doc ON doc.id=doc_id WHERE corpus=?", (self.require(name),)
        ).fetchone()[0]
        return dict(chunks=total, fts5=self.fts, indexes=[dict(r) for r in self.db.execute(sql, (name,))])

    def clear_index(self, name, model):
        self.db.execute(
            """DELETE FROM vector WHERE model=? AND chunk_id IN
                        (SELECT chunk.id FROM chunk JOIN doc ON doc.id=doc_id WHERE corpus=?)""",
            (model, self.require(name)),
        )

    def index(self, name, model, tools):
        from . import embedding
        config = self.configs("embedding").get(model)
        if not config:
            raise ValueError("请先配置 Embedding")
        self.clear_index(name, model)
        rows = self.db.execute(ROWS + "WHERE corpus=? ORDER BY chunk.id", (name,))
        dim = None
        while batch := rows.fetchmany(16):
            tools._check_cancelled()
            vectors = embedding.embed(config, [r["text"] for r in batch], tools)
            for row, v in zip(batch, vectors):
                if dim and len(v) != dim:
                    raise ValueError("向量维度不一致")
                dim = len(v)
                self.db.execute("INSERT INTO vector VALUES(?,?,?)", (row["id"], model, v.tobytes()))
        self.save("active", name, model)
        return self.status(name)

    def semantic(self, name, model, query, tools):
        from . import embedding
        config = self.configs("embedding")[model]
        vector = embedding.embed(config, [query], tools)[0]
        rows = self.db.execute(
            """SELECT chunk_id,data FROM vector JOIN chunk ON chunk.id=chunk_id
                               JOIN doc ON doc.id=doc_id WHERE corpus=? AND model=?""",
            (name, model),
        )
        scores = ((embedding.similarity(blob, vector), k) for k, blob in rows)
        return [k for score, k in heapq.nlargest(80, scores) if score > 0]

    def resolve_mode(self, name, mode, tools):
        status = self.status(name)
        model = self.configs("active").get(name)
        ready = any(r["model"] == model and r["indexed_chunks"] == status["chunks"] for r in status["indexes"])
        if mode == "auto":
            mode = (
                "hybrid" if ready and tools.search_enabled and tools.permission_mode() != "read-only" else "keyword"
            )
        if mode != "keyword":
            if not ready or not tools.search_enabled or tools.permission_mode() == "read-only":
                raise ValueError("请启用联网、允许请求并建立完整向量索引，或使用 keyword")
        return mode, model

    def search(self, name, query, tools, mode="auto", limit=5):
        if not 1 <= len(query.strip()) <= 512 or mode not in ("auto", "keyword", "vector", "hybrid"):
            raise ValueError("请指定有效模式与 1–512 字符的查询")
        mode, model = self.resolve_mode(name, mode, tools)
        rankings = []
        if mode != "keyword":
            rankings.append(self.semantic(name, model, query, tools))
        if mode != "vector":
            rankings.append(self.keyword(name, query))
        scores = {}
        for ranking in rankings:
            for rank, key in enumerate(ranking, 1):
                scores[key] = scores.get(key, 0) + 1 / (60 + rank)
        hits = [
            dict(self.db.execute(ROWS + "WHERE chunk.id=?", (k,)).fetchone())
            for k in sorted(scores, key=scores.get, reverse=True)[:limit]
        ]
        return dict(mode=mode, results=hits)
