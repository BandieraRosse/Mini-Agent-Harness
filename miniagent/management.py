"""Local management actions shared by terminal and authenticated browser."""

from contextlib import nullcontext
import json
import shlex

from . import profiles, rag

RAG_COMMANDS = {"/corpus", "/embedding"}
ACTIONS = {
    "/agent": {
        "list": "",
        "create": "名称 描述 提示词 [模型] [工具] [技能]",
        "edit": "名称 描述 提示词 [模型] [工具] [技能]",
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
        "add": "名称 资源路径 来源文件",
        "remove": "名称 资源路径",
        "attach": "名称 资源路径",
    },
}
READ = {"list", "show", "read", "docs", "status", "search", "attach", "off"}
NO_DB = {"/skills": {"show", "attach", "list", "add", "remove", "create", "edit"}}


def actions(rag_enabled):
    if not rag_enabled:
        return ACTIONS
    from .rag.management import RAG_ACTIONS
    agent = ACTIONS["/agent"].copy()
    for op in ("create", "edit"):
        agent[op] += " [语料库]"
    return {**RAG_ACTIONS, "/agent": agent, "/skills": {**ACTIONS["/skills"], "link": "名称 语料库"}}


def _handler(command):
    if command in RAG_COMMANDS:
        from .rag import management
        return management.corpus if command == "/corpus" else management.embeddings
    return {"/agent": profiles.agents, "/skills": profiles.manage_skill}[command]


def parse(command, argument, specs):
    if argument.startswith("["):
        parts = json.loads(argument)
        if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
            raise ValueError("参数必须为字符串数组")
    else:
        lex = shlex.shlex(argument, posix=True)
        lex.whitespace_split, lex.escape, lex.commenters = True, "", ""
        parts = list(lex)
    op, *args = parts or ["list"]
    spec = specs.get(op)
    if spec is None or not len(spec.split()) - spec.count("[") <= len(args) <= len(spec.split()):
        raise ValueError(f"用法 {command} {op} {spec or ''}，参见 {command} help")
    if any(not x.strip() or "\0" in x or len(x) > 64000 for x in args):
        raise ValueError("参数为空或过长")
    return op, args


def _open_db(app, command, op, write):
    if op in NO_DB.get(command, set()):
        return nullcontext(None)
    from .rag import knowledge
    if not write and not knowledge.location(app.workspace).exists():
        return None
    return knowledge.connect(app.workspace, write)


def _requires_rag(command, op, args):
    if command in RAG_COMMANDS or (command, op) == ("/skills", "link"):
        return True
    if command == "/agent" and op in ("create", "edit"):
        return len(args) > len(ACTIONS[command][op].split())
    return False


def perform(app, command, op, args):
    tools = app.agent.tools
    if not tools.rag_enabled and _requires_rag(command, op, args):
        raise ValueError(rag.DISABLED_MESSAGE)
    write = op not in READ and not (command == "/agent" and op == "use")
    if write:
        if app.ui.approval == "read-only" or not tools._approve_file(
            f"{command} {op} " + json.dumps(args, ensure_ascii=False)
        ):
            raise ValueError("未批准管理操作")
    manager = _open_db(app, command, op, write)
    if manager is None:
        if op == "list":
            return []
        if op != "off":
            raise ValueError("当前工作区尚未建立知识库或配置")
        manager = nullcontext(None)
    with manager as db:
        result = _handler(command)(app, db, op, args)
    if write and command in ("/skills", "/corpus") and op not in ("publish", "export"):
        profiles.bind(app)
    return result


def browse(app, data):
    if not getattr(app.agent.tools, "rag_enabled", False):
        raise ValueError(rag.DISABLED_MESSAGE)
    from .rag.management import browse as browse_documents
    return browse_documents(app, data)


def overview(app):
    from .rag import knowledge
    rag_enabled = app.agent.tools.rag_enabled
    data = dict(
        active=app.session.data.get("agent_profile"),
        rag_enabled=rag_enabled,
        actions=actions(rag_enabled),
        skills=profiles.manage_skill(app, None, "list", []),
        corpora=[],
        agents={},
        embeddings={},
    )
    if knowledge.location(app.workspace).exists():
        with knowledge.connect(app.workspace) as db:
            data.update(agents=db.configs("agent"), links=db.configs("links") if rag_enabled else {})
            if rag_enabled:
                data.update(corpora=db.libraries(), embeddings=db.configs("embedding"))
    return app.redact.value(data)


def handle(app, command, argument):
    if (command not in ACTIONS and command not in RAG_COMMANDS) or (command == "/skills" and not argument):
        return False
    dispatch(app, command, argument)
    return True


def dispatch(app, command, argument):
    available = actions(app.agent.tools.rag_enabled)
    if command not in available:
        raise ValueError(rag.DISABLED_MESSAGE)
    if command == "/corpus" and argument.split(maxsplit=1)[:1] == ["embedding"]:
        command, argument = "/embedding", argument[len("embedding"):].strip()
    if argument == "help":
        app.ui.print("\n".join(f"{command} {k} {v}" for k, v in available[command].items()))
        if command == "/corpus":
            app.ui.print("/corpus embedding help · 向量模型设置")
        return
    op, args = parse(command, argument, available[command])
    if app.redact(argument) != argument:
        raise ValueError("请勿在命令参数中包含密钥")
    result = perform(app, command, op, args)
    output = json.dumps(result, ensure_ascii=False, indent=2) if result is not None else "完成"
    app.ui.print(app.redact(output))
