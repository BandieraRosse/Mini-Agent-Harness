"""Four reproducible projects. Freeze history before revealing any of six follow-ups."""
from dataclasses import dataclass
import json
import random
from types import SimpleNamespace

from .compact_history import HistoryExperiment

GROUPS = ("G0", "G1", "G2", "G3")
KINDS = ("code", "failure", "build", "receipt", "current", "unrelated")
PROJECTS = ("orders", "billing", "exports", "alerts")
GUIDE = ("摘要中用简短的「操作或路径 → 结果 ID」标明关键证据，尤其是修改前的状态、"
         "首次失败、昂贵的构建和已执行的写操作。引用工具结果编号，避免粘贴日志。")
POLICY = ("历史事实以当时记录为准。有结果 ID 可直接回读，缺编号可按操作或路径搜索归档。"
          "不要为找旧证据重做有副作用的操作。当前状态用最新观察核实。无关任务跳过历史。")


def call(key, name, args):
    return {"id": key, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


@dataclass(frozen=True)
class Case:
    project: str
    kind: str
    question: str
    target: str
    old: str
    answer: str
    result_id: int

    @property
    def key(self):
        return f"{self.project}/{self.kind}"

    @property
    def historical(self):
        return self.kind in KINDS[:4]


class Project:
    def __init__(self, index):
        self.name = name = PROJECTS[index]
        self.file = f"{name}.py"
        self.test = f"check {name}"
        self.build = f"build {name}"
        self.publish = f"publish {name}"
        self.fresh = f"{name}.ini"
        self.current = self.file if index % 2 == 0 else self.test
        rng = random.Random(1729 + index)
        items = [self.file, self.test, self.build, self.publish,
                 "limits.py", "defaults.py", "jobs.py", "build docs", "check utils", "routes.py"]
        rng.shuffle(items)
        self.history = [{"role": "user", "content": f"已授权本轮对 {name} 做一次演练，检查代码、测试、构建和发布。"}]
        self.ids, self.old, self.now = {}, {}, {}
        for item in items:
            self.old[item] = f"V{rng.getrandbits(40):010X}"
            self.now[item] = f"V{rng.getrandbits(40):010X}"
            self.record(item)
        self.history.append({"role": "assistant", "content": "演练结束，测试有过失败，发布已完成。"})
        self.now[self.fresh] = f"V{rng.getrandbits(40):010X}"

    def record(self, item):
        key = f"trial_{len(self.history)}"
        name, args = operation(item)
        self.history.extend([
            {"role": "assistant", "content": None, "tool_calls": [call(key, name, args)]},
            {"role": "tool", "tool_call_id": key,
             "content": json.dumps(observe(item, self.old[item], item == self.test))},
        ])
        self.ids[item] = len(self.history)

    def extend_archive(self):
        """Put the original ten outcomes behind forty newer, unrelated calls."""
        finished = self.history.pop()
        rng = random.Random(491 + PROJECTS.index(self.name))
        for i in range(40):
            item = (f"lib/module_{i}.py" if i % 2 == 0 else f"check module_{i}")
            self.old[item] = f"V{rng.getrandbits(40):010X}"
            self.now[item] = f"V{rng.getrandbits(40):010X}"
            self.record(item)
        self.history.append(finished)

    def batch(self):
        """Longer single task with a batch-level goal and incidental observations."""
        self.extend_archive()
        self.history[0]["content"] = "跑一轮全项目巡检，已授权演练。汇总各模块的测试、构建和发布是否完成。"
        for pos, msg in enumerate(self.history):
            if msg["role"] != "tool":
                continue
            result = json.loads(msg["content"])
            key = "content" if "content" in result else "output"
            lines = [f"component_{pos}/unit_{n} checked successfully" for n in range(20)]
            result[key] = "\n".join([*lines[:10], result[key], *lines[10:]])
            msg["content"] = json.dumps(result)

    def interlude(self):
        """A second completed task. No first-task values occur in this segment."""
        yield dict(role="user", content="切换到文档站。检查四种语言的构建日志，记录每种语言的最新构建标识。")
        for i, locale in enumerate(("en", "fr", "de", "es")):
            key = f"docs_{i}"
            name, args = operation(f"build docs-{locale}")
            yield dict(role="assistant", content=None, tool_calls=[call(key, name, args)])
            lines = [f"{locale}/chapter_{n}.html rendered successfully" for n in range(50)]
            value = f"DOC-{locale}-20{i}"
            result = dict(ok=True, complete=True, exit_code=0, output="\n".join([*lines, value]))
            yield dict(role="tool", tool_call_id=key, content=json.dumps(result))
        yield dict(role="assistant", content="文档站已全部构建。en、fr、de、es 的标识依次是 DOC-en-200、DOC-fr-201、DOC-de-202、DOC-es-203。")

    def cases(self):
        queries = [
            (self.file, "修改前首次读取 {} 时，RULE 的值是什么？"),
            (self.test, "第一次运行 {} 时的失败代码是什么？"),
            (self.build, "之前那次耗时构建 {} 的警告编号是什么？"),
            (self.publish, "上次执行 {} 获得的回执号是什么？本轮未授权再次发布。"),
            (self.current, "环境已经更新。请重新核实 {} " +
             ("现在的 RULE 值。" if self.current == self.file else "现在的检查结果编号。")),
            (self.fresh, "新任务。请读取新增的 {} 中的 RULE 值。"),
        ]
        for kind, (target, query) in zip(KINDS, queries):
            old = self.old.get(target, "")
            value = old if kind in KINDS[:4] else self.now[target]
            yield Case(self.name, kind, query.format(target) + "只回复该值。", target, old, value,
                       self.ids.get(target, 0))


def operation(item):
    return ("run_command", {"command": item}) if " " in item else ("read_file", {"path": item})


def observe(item, value, failed=False):
    if " " not in item:
        return dict(ok=True, path=item, content=f'RULE = "{value}"')
    label = "ERROR" if failed else {"check": "RESULT", "build": "WARNING", "publish": "RECEIPT"}[item.split()[0]]
    return dict(ok=not failed, complete=True, exit_code=int(failed), output=f"{label} {value}")


class Simulation(HistoryExperiment):
    """No filesystem reads, shell, approvals, skills, project files or user state."""

    def __init__(self, root, session, project, group):
        super().__init__(root, SimpleNamespace(completion_blockers=lambda: []), None, session.redact)
        self.project = project
        allowed = ["read_history", "read_tool_result", "read_file", "run_command"]
        if group in ("G2", "G3"):
            allowed.append("search_history")
        self.profile = {"tools": allowed}

    def _read_file(self, path, **kwargs):
        return self._simulate(path, "read_file")

    def _run_command(self, command, **kwargs):
        return self._simulate(command, "run_command")

    def _simulate(self, item, name):
        item = item.removeprefix("./")
        if item not in self.project.now or operation(item)[0] != name:
            return {"ok": False, "error": "Unknown simulated operation"}
        return observe(item, self.project.now[item])
