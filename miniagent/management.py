"""Local management actions shared by terminal and authenticated browser."""

from contextlib import nullcontext
import json
from pathlib import Path
import shlex

from . import documents, embedding, knowledge, profiles
from .config import _clean_key, write_private
from .storage import workspace_root
from .tools.search import BINARY_SUFFIXES, _ScanState

ACTIONS = {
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
    "/agent": {
        "list": "",
        "create": "名称 描述 提示词 [模型] [工具] [技能] [语料库]",
        "edit": "名称 描述 提示词 [模型] [工具] [技能] [语料库]",
        "copy": "名称 新名称",
        "use": "名称",
        "delete": "名称",
        "off": "",
    },
    "/skills": {
        "list": "",
        "show": "名称",
        "create": "名称 描述 正文",
        "edit": "名称 描述 正文",
        "delete": "名称",
        "enable": "名称",
        "disable": "名称",
        "link": "名称 语料库",
        "add": "名称 资源路径 来源文件",
        "remove": "名称 资源路径",
        "attach": "名称 资源路径",
    },
}
READ = {"list", "show", "read", "docs", "status", "search", "attach", "off"}
NO_DB = {"/skills": {"show", "attach", "list", "add", "remove", "create", "edit"}}


def parse(command, argument):
    if argument.startswith("["):
        parts = json.loads(argument)
        if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
            raise ValueError("参数必须为字符串数组")
    else:
        lex = shlex.shlex(argument, posix=True)
        lex.whitespace_split, lex.escape, lex.commenters = True, "", ""
        parts = list(lex)
    op, *args = parts or ["list"]
    spec = ACTIONS[command].get(op)
    if spec is None or not len(spec.split()) - spec.count("[") <= len(args) <= len(spec.split()):
        raise ValueError(f"用法 {command} {op} {spec or ''}，参见 {command} help")
    if any(not x.strip() or "\0" in x or len(x) > 64000 for x in args):
        raise ValueError("参数为空或过长")
    return op, args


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


def number(value):
    result = int(value)
    if not 0 <= result <= 2147483647:
        raise ValueError("编号或偏移无效")
    return result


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


def publish(tools, filename, data):
    with tools._write_lock():
        path = tools._path(filename)
        if path.exists():
            raise FileExistsError("请指定新文件")
        path.parent.mkdir(parents=True, exist_ok=True)
        tools._publish_new_file(path, data)
    return str(path)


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


HANDLERS = {
    "/corpus": corpus,
    "/embedding": embeddings,
    "/agent": profiles.agents,
    "/skills": profiles.manage_skill,
}


def perform(app, command, op, args):
    tools = app.agent.tools
    write = op not in READ and not (command == "/agent" and op == "use")
    if write:
        if app.ui.approval == "read-only" or not tools._approve_file(
            f"{command} {op} " + json.dumps(args, ensure_ascii=False)
        ):
            raise ValueError("未批准管理操作")
    manager = nullcontext(None)
    if op not in NO_DB.get(command, set()):
        if not write and not knowledge.location(app.workspace).exists():
            if op == "list":
                return []
            if op != "off":
                raise ValueError("当前工作区尚未建立知识库或配置")
        else:
            manager = knowledge.connect(app.workspace, write)
    with manager as db:
        result = HANDLERS[command](app, db, op, args)
    if write and command in ("/skills", "/corpus") and op not in ("publish", "export"):
        profiles.bind(app)
    return result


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


def overview(app):
    data = dict(
        active=app.session.data.get("agent_profile"),
        actions=ACTIONS,
        skills=profiles.manage_skill(app, None, "list", []),
        corpora=[],
        agents={},
        embeddings={},
    )
    if knowledge.location(app.workspace).exists():
        with knowledge.connect(app.workspace) as db:
            data.update(
                corpora=db.libraries(),
                agents=db.configs("agent"),
                embeddings=db.configs("embedding"),
                links=db.configs("links"),
            )
    return app.redact.value(data)


def handle(app, command, argument):
    if command not in ACTIONS or command == "/skills" and not argument:
        return False
    dispatch(app, command, argument)
    return True


def dispatch(app, command, argument):
    if command == "/corpus" and argument.split(maxsplit=1)[:1] == ["embedding"]:
        command, argument = "/embedding", argument[len("embedding"):].strip()
    if argument == "help":
        app.ui.print("\n".join(f"{command} {k} {v}" for k, v in ACTIONS[command].items()))
        if command == "/corpus":
            app.ui.print("/corpus embedding help · 向量模型设置")
        return
    op, args = parse(command, argument)
    if app.redact(argument) != argument:
        raise ValueError("请勿在命令参数中包含密钥")
    result = perform(app, command, op, args)
    output = json.dumps(result, ensure_ascii=False, indent=2) if result is not None else "完成"
    app.ui.print(app.redact(output))
