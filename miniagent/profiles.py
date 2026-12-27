"""User-managed workspace profiles and local Skill resources."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import rag, skills
from .config import write_private
from .storage import checked, workspace_root


def bind(app, *, refresh_skills=True):
    tools = app.agent.tools
    name = app.session.data.get("agent_profile")
    app.skills.disabled = set()
    tools.links = {}
    tools.has_corpus = False
    profile = None
    db_path = checked(workspace_root(app.workspace) / "knowledge.sqlite3")
    if db_path.is_file():
        from .rag import knowledge
        with knowledge.connect(app.workspace) as db:
            rag_enabled = bool(getattr(tools, "rag_enabled", False))
            tools.has_corpus = bool(db.libraries()) if rag_enabled else False
            app.skills.disabled = {"workspace:" + x for x in db.configs("disabled")}
            tools.links = db.configs("links") if rag_enabled else {}
            profile = db.configs("agent").get(name)
    if name and profile is None:
        app.ui.notice("原 Agent 已删除，工具暂停使用。请 /agent off 或重新选择。")
        profile = dict(tools=[], skills=[], corpora=[])
    tools.profile = profile
    app.agent.fixed = fixed(app)
    app.skills.allowed = (profile or {}).get("skills")
    if refresh_skills:
        app.skills.refresh()
    else:
        app.skills.apply_filters()


def select(app, name, profile):
    if app.agent.can_continue or app.session.data.get("status") == "running":
        raise ValueError("请先完成或取消当前回合")
    if name:
        app.session.data["agent_profile"] = name
    else:
        app.session.data.pop("agent_profile", None)
    if model := profile.get("model"):
        app.config = app.model_config(model)
        app.agent.client = app.make_client(app.config)
        app.session.data["model"] = model
        app.update_header()
    app.session.save()
    bind(app)
    return dict(agent=name, model=app.config.model)


def profile_data(app, db, fields, previous=None):
    data = {}
    for key, value in zip(("description", "prompt", "model", "tools", "skills", "corpora"), fields):
        if value == "-":
            continue
        if key in ("tools", "skills", "corpora"):
            data[key] = [] if value == "[]" else value.split(",")
        else:
            data[key] = value
    if any(c.isspace() for c in data.get("model", "")):
        raise ValueError("模型 ID 不能含空格")
    if set(data.get("skills", [])) - app.skills.discovered.keys():
        raise ValueError("请使用带 workspace: / system: / global: 的完整 Skill 名称")
    if set(data.get("tools", [])) - app.agent.tools._specs.keys():
        raise ValueError("工具名不存在")
    for name in data.get("corpora", []):
        db.require(name)
    if not app.agent.tools.rag_enabled and "corpora" in (previous or {}):
        # A hidden field must not broaden access on the next opt-in.
        data["corpora"] = previous["corpora"]
    return data


def agents(app, db, op, args):
    profiles = db.configs("agent")
    current = app.session.data.get("agent_profile")
    if op == "list":
        return dict(active=current, agents=profiles, tools=list(app.agent.tools._specs))
    if op == "off":
        return select(app, None, {})
    from .rag import knowledge
    name = knowledge.valid(args[0])
    if op != "create" and name not in profiles:
        raise ValueError("Agent 不存在")
    if op == "use":
        return select(app, name, profiles[name])
    if op == "delete":
        if name == current:
            raise ValueError("请先 /agent off")
        db.forget("agent", name)
        return name
    target = knowledge.valid(args[1]) if op == "copy" else name
    if op != "edit" and target in profiles:
        raise ValueError("Agent 已存在")
    if target == current:
        raise ValueError("请先 /agent off 再编辑")
    data = profiles[name] if op == "copy" else profile_data(app, db, args[1:], profiles.get(target))
    db.save("agent", target, data)
    return data


def folder(app, name):
    from .skill_admin import _name
    root = app.workspace / ".agents" / "skills" / _name(name)
    return checked(root)


def write_skill(app, op, args):
    from .skill_admin import validate
    name, description, body = args
    target = folder(app, name)
    if (op == "create") == target.exists():
        raise ValueError("请确认 Skill 名称和创建/编辑操作")
    header = json.dumps(description, ensure_ascii=False)
    text = f"---\nname: {name}\ndescription: {header}\n---\n{body}\n"
    with TemporaryDirectory() as staging:
        directory = Path(staging).resolve() / name
        directory.mkdir()
        (directory / "SKILL.md").write_text(text, encoding="utf-8")
        validate(directory)
    if op == "create":
        target.mkdir(parents=True)
    else:
        validate(target)
    write_private(checked(target / "SKILL.md"), text)
    return name


def fixed(app):
    messages = app.redact.value(app.fixed)
    if prompt := (getattr(app.agent.tools, "profile", None) or {}).get("prompt"):
        messages.append({"role": "system", "content": app.redact(prompt)})
    return messages


def destination(root, path):
    from .tools.files import _protected
    parts = path.split("/")
    if (
        parts[0] not in ("assets", "templates", "references")
        or len(parts) < 2
        or _protected(parts)
        or any(not p or p.startswith(".") or "\\" in p or ":" in p for p in parts)
    ):
        raise ValueError("请使用 assets/、templates/ 或 references/ 内的相对路径")
    return checked(root.joinpath(*parts))


def resource(app, op, args):
    from . import images
    from .skill_admin import validate
    from .tools.files import _protected
    root = folder(app, args[0])
    validate(root)
    if op == "show":
        paths = [
            str(p.relative_to(root))
            for p in root.rglob("*")
            if p.is_file() and p.resolve() == p and not _protected(p.relative_to(root).parts)
        ]
        return dict(
            description=skills.metadata(root).description, body=skills.instructions(root), files=paths[:200]
        )
    path = args[1]
    dest = destination(root, path)
    if op == "attach":
        if "workspace:" + args[0] not in app.skills.entries:
            raise ValueError("Skill 未启用")
        app.add_images([images.read_image(skills._file(root, path))])
    elif op == "remove":
        dest.unlink()
    else:
        source = app.agent.tools._path(args[2], read_only=True)
        if not source.is_file() or source.stat().st_size > 16 << 20:
            raise ValueError("只支持 16 MiB 以内文件")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as output:
            output.write(source.read_bytes())
    return path


def manage_skill(app, db, op, args):
    if op in ("create", "edit"):
        return write_skill(app, op, args)
    if op in ("show", "add", "remove", "attach"):
        return resource(app, op, args)
    if op == "list":
        return {
            k: dict(description=v.description, enabled=k in app.skills.entries)
            for k, v in app.skills.discovered.items()
        }
    from .skill_admin import _name
    key = "workspace:" + _name(args[0])
    if key not in app.skills.discovered:
        raise ValueError("未找到工作区 Skill")
    if op == "delete":
        target = folder(app, args[0])
        target.rename(target.with_name(".removed-" + uuid4().hex))
        db.forget("disabled", args[0])
    elif op == "disable":
        db.save("disabled", args[0], True)
    elif op == "enable":
        db.forget("disabled", args[0])
    elif op == "link":
        if not getattr(app.agent.tools, "rag_enabled", False):
            raise ValueError(rag.DISABLED_MESSAGE)
        db.save("links", args[0], [db.require(c) for c in args[1].split(",")] if args[1] != "-" else [])
    if op == "delete":
        db.forget("links", args[0])
    return key
