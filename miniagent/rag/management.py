"""Isolated RAG / corpus and embedding management handlers."""

from pathlib import Path

from ..config import _clean_key, write_private
from ..storage import workspace_root
from ..tools.search import BINARY_SUFFIXES, _ScanState
from . import documents, embedding, knowledge

RAG_ACTIONS = {
    "/corpus": {
        "list": "",
        "create": "库名",
        "rename": "库名 新名称",
        "delete": "库名",
        "add": "库名 路径",
        "update": "库名 文档ID",
        "remove": "库名 文档ID",
        "docs": "库名 [偏移]",
        "read": "库名 文档ID [偏移]",
        "search": "库名 查询 [模式]",
        "status": "库名",
        "index": "库名 模型别名",
        "unindex": "库名 模型别名",
        "use": "库名 模型别名",
        "export": "库名 查询 输出路径 [模式]",
        "publish": "输出路径",
    },
    "/embedding": {"list": "", "set": "别名 完整接口地址 模型ID", "delete": "别名", "key": "别名"},
}


def completions():
    from ..input import Command
    return (
        Command("corpus", "语料库与检索", "[操作]", (*RAG_ACTIONS["/corpus"], "embedding", "help")),
        Command("embedding", "向量服务", "[操作]", (*RAG_ACTIONS["/embedding"], "help")),
    )


def number(value):
    result = int(value)
    if not 0 <= result <= 2147483647:
        raise ValueError("编号或偏移无效")
    return result


def ingest(db, tools, name, source):
    base = tools._path(source, read_only=True)
    if not base.is_dir():
        return db.import_file(name, base, tools)
    scan = _ScanState()
    paths = list(tools._walk(base, scan, (), tools._check_cancelled, BINARY_SUFFIXES - {".docx", ".pdf"}))
    if scan.truncated or len(paths) > 1000:
        raise ValueError("目录过大，请缩小导入范围")
    counts = dict(added=0, updated=0, unchanged=0, skipped=[])
    for entry in paths:
        filename = str(entry.relative_to(tools.workspace))
        tools._check_cancelled()
        if Path(filename).suffix.lower()[1:] not in documents.FORMATS:
            continue
        try:
            path = tools._path(filename, read_only=True)
            if path.is_relative_to(workspace_root(tools.workspace)):
                continue
            counts[db.import_file(name, path, tools)] += 1
        except (OSError, ValueError) as exc:
            counts["skipped"].append([filename, str(exc)])
    return counts


def relink(db, old, new):
    for kind in ("agent", "links"):
        for key, data in db.configs(kind).items():
            names = data.get("corpora", []) if kind == "agent" else data
            if old in names:
                if not new:
                    raise ValueError(f"请先解除 {kind} {key} 的关联")
                names[names.index(old)] = new
                db.save(kind, key, data)
    if model := db.configs("active").get(old):
        db.forget("active", old)
        if new:
            db.save("active", new, model)


def index_action(db, tools, op, name, model):
    if op == "index":
        if not tools.search_enabled:
            raise ValueError("请先 /search on")
        return db.index(name, model, tools)
    if op == "unindex":
        db.clear_index(name, model)
        if db.configs("active").get(name) == model:
            db.forget("active", name)
    else:
        if not any(r["model"] == model for r in db.status(name)["indexes"]):
            raise ValueError("请先建立索引")
        db.save("active", name, model)
    return db.status(name)


def publish(tools, filename, data):
    with tools._write_lock():
        path = tools._path(filename)
        if path.exists():
            raise FileExistsError("请指定新文件")
        path.parent.mkdir(parents=True, exist_ok=True)
        tools._publish_new_file(path, data)
    return str(path)


def document_action(db, tools, op, name, args):
    if op == "docs":
        return db.docs(name, number(args[0]) if args else 0)
    if op == "add":
        return ingest(db, tools, name, args[0])
    if op == "remove":
        return db.remove(name, number(args[0]))
    if op == "update":
        rows = db.read(name, number(args[0]))
        if not rows:
            raise ValueError("文档不存在")
        return ingest(db, tools, name, rows[0]["path"])
    if op == "read":
        return db.read(name, number(args[0]), number(args[1]) if len(args) > 1 else 0)
    if op == "search":
        return db.search(name, args[0], tools, *args[1:])
    query, filename, *mode = args
    path = tools._path(filename)
    hits = db.search(name, query, tools, *mode)["results"]
    data = documents.report(query, hits, path.suffix)
    return publish(tools, filename, data)


def corpus(app, db, op, args):
    if op == "publish":
        data = documents.published(app.session, Path(args[0]).suffix)
        return publish(app.agent.tools, args[0], data)
    if op == "list":
        return db.libraries()
    if op == "create":
        return db.create(args[0])
    name = db.require(args[0])
    if op == "status":
        return dict(active=db.configs("active").get(name), **db.status(name))
    if op in ("delete", "rename"):
        relink(db, name, args[1] if op == "rename" else None)
        return db.rename(*args) if op == "rename" else db.remove(name)
    if op in ("index", "unindex", "use"):
        return index_action(db, app.agent.tools, op, *args)
    return document_action(db, app.agent.tools, op, name, args[1:])


def embeddings(app, db, op, args):
    configs = db.configs("embedding")
    if op == "list":
        return configs
    name = args[0]
    if op == "set":
        data = embedding.settings(*args[1:])
        if configs.get(name) == data:
            return data
    elif name not in configs:
        raise ValueError("向量服务不存在")
    if op == "key":
        if app.saved_only or not app.ui.tty:
            raise ValueError("请使用交互终端设置密钥")
        key = _clean_key(app.ui.ask("Embedding API key", secret=True))
        app.redact.add(key)
        write_private(embedding.key_file(configs[name]["url"]), key)
        return name
    db.db.execute("DELETE FROM vector WHERE model=?", (name,))
    for lib, active in db.configs("active").items():
        if active == name:
            db.forget("active", lib)
    if op == "set":
        db.save("embedding", name, data)
    else:
        db.forget("embedding", name)
    return name


def browse(app, data):
    name = data.get("corpus")
    if not isinstance(name, str):
        raise ValueError("请指定语料库")
    offset = number(str(data.get("offset", 0)))
    with knowledge.connect(app.workspace) as db:
        if "doc" in data:
            rows = db.read(name, number(str(data["doc"])), offset, 5)
            result = dict(rows=rows[:4], more=len(rows) > 4)
        else:
            rows = db.docs(name, offset, 21)
            result = dict(rows=rows[:20], more=len(rows) > 20, status=db.status(name))
    return app.redact.value(result)
