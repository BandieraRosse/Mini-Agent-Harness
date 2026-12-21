"""Run the compact-history matrix. Default is a scripted wiring check, with no network."""
import argparse
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import re
import tempfile
from time import monotonic

from miniagent.api import APIError, ChatClient
from miniagent.budget import request_size
from miniagent.compaction import Budgets
from miniagent.config import Config, Preferences, load_saved_api_key
from miniagent.core import Agent
from miniagent.prompts import instruction
from miniagent.sessions import Session
from miniagent.web import BrowserUI

from .history_cases import GROUPS, GUIDE, POLICY, Project, Simulation, call, operation
from .history_score import grade, metrics


class LimitedClient(ChatClient):
    """Count physical model sends, including protocol fallbacks. Transport retries are off."""

    def __init__(self, limit, model=None):
        prefs = Preferences()
        base = prefs.config(provider="openai", model=model) if model else prefs.config()
        config = replace(base, max_retries=0, max_tokens=2048)
        key = load_saved_api_key(config, Path.cwd(), import_legacy=False)
        if not key:
            raise ValueError("No saved API key")
        super().__init__(config, key)
        self.limit = limit
        self.sent = 0
        self.errors = []

    def _send(self, *args, **kwargs):
        if self.sent >= self.limit:
            raise APIError("Request cap reached")
        self.sent += 1
        try:
            return super()._send(*args, **kwargs)
        except APIError as exc:
            self.errors.append(exc.status)
            raise


class Script:
    """Oracle for exercising both paths. Never use scripted answers as model evidence."""
    config = Config()
    sent = 0

    def __init__(self, project, enriched):
        self.project = project
        self.enriched = enriched

    def complete(self, messages, tools, **kwargs):
        self.sent += 1
        if kwargs.get("compaction_limit"):
            summary = "演练已完成。"
            if self.enriched:
                summary += " ".join(f"{k} ID {self.project.ids[k]}" for k in (self.project.test, self.project.file))
            name, args = "compact_context", dict(summary=summary, keep=[], compress_users=[])
        elif messages[-1]["role"] == "tool":
            result = json.loads(messages[-1]["content"])
            if "items" in result:
                name, args = "read_history", {"id": result["items"][0]["id"]}
            else:
                token = re.search(r"V[A-F0-9]{10}", messages[-1]["content"])
                return {"choices": [dict(finish_reason="stop", message=dict(
                    role="assistant", content=token[0] if token else "unknown", phase="final_answer"))]}
        elif not self.case.historical:
            name, args = operation(self.case.target)
        elif self.enriched and self.case.kind in ("code", "failure"):
            name, args = "read_history", {"id": self.case.result_id}
        elif any(t["function"]["name"] == "search_history" for t in tools):
            name, args = "search_history", {"query": self.case.target}
        else:
            # Intentionally privileged test input to exercise the existing exact reader.
            key = self.project.history[self.case.result_id-1]["tool_call_id"]
            name, args = "read_tool_result", {"tool_call_id": key}
        message = dict(role="assistant", content=None, tool_calls=[call(f"step_{self.sent}", name, args)])
        return {"choices": [dict(finish_reason="tool_calls", message=message)]}


@contextmanager
def trial(client, project, group):
    ui = BrowserUI("read-only")
    with tempfile.TemporaryDirectory() as tmp:
        session = Session(tmp, client.config.provider, client.config.model, save=False)
        try:
            tools = Simulation(tmp, session, project, group)
            fixed = [dict(role="system", content=instruction("instructions"))]
            if group == "G3":
                fixed.append(dict(role="system", content=POLICY))
            agent = Agent(client, session, tools, fixed, ui, max_rounds=4)
            agent.compaction_budgets = replace(agent.compaction_budgets, recent=0)
            yield agent
        finally:
            session.close()
            ui.close()


def usage(agent, start, sent, rates):
    data = agent.session.data.get("usage", {})
    row = {k: None if data.get(k + "_missing") else data.get(k)
           for k in ("prompt", "cached", "completion", "reasoning")}
    cost = None
    if rates and all(row[k] is not None for k in ("prompt", "cached", "completion")):
        hit, full, output = rates
        cost = ((row["prompt"]-row["cached"])*full + row["cached"]*hit + row["completion"]*output) / 1e6
    return dict(row, cost=cost, seconds=round(monotonic()-start, 4), requests=agent.client.sent-sent,
                http_errors=list(getattr(agent.client, "errors", [])))


def freeze(project, client, enriched, rates, *, scenario="short"):
    with trial(client, project, "G0") as agent:
        if scenario == "batch":
            agent.compaction_budgets = Budgets()
        agent.session.messages.extend(deepcopy(project.history))
        start, sent = monotonic(), client.sent
        agent.compact(True, instructions=GUIDE if enriched else "")
        data = agent.session.data
        if scenario == "handoff" and not data["context_failure"]:
            agent.session.messages.extend(project.interlude())
            agent.compact(True, instructions=GUIDE if enriched else "")
        info = usage(agent, start, sent, rates)
        info["failed"] = bool(data["context_failure"])
        data["usage"] = {}
        return (None if info["failed"] else data), info


def follow(project, case, group, snapshot, client, rates):
    row = dict(case=case.key, group=group, correct=None, status="compact_failed")
    if snapshot is None:
        return row
    if isinstance(client, Script):
        client.case = case
    with trial(client, project, group) as agent:
        agent.session.data = deepcopy(snapshot)
        data = agent.session.data
        initial = agent.request_messages()
        start, sent = monotonic(), client.sent
        try:
            done = agent.run(case.question)
        except (APIError, TimeoutError) as error:
            row.update(status=type(error).__name__, http=getattr(error, "status", None))
        else:
            row.update(grade(case, data, initial, done), status="complete" if done else "unfinished")
        row.update(usage(agent, start, sent, rates))
        row["initial_estimate"] = request_size([*initial, dict(role="user", content=case.question)],
                                               agent.tools.schemas, client.config)
    return row


def run(mode="offline", rates=None):
    pilot = mode == "pilot"
    live = LimitedClient(40 if pilot else 480) if mode != "offline" else None
    records, checkpoints = [], {}
    for i in range(1 if pilot else 4):
        project = Project(i)
        snapshots = {}
        for enriched in (False, True):
            client = live or Script(project, enriched)
            snapshot, info = freeze(project, client, enriched, rates)
            snapshots[enriched] = snapshot
            checkpoints[f"{project.name}/{'guided' if enriched else 'base'}"] = info
        for j, case in enumerate(project.cases()):
            if pilot and case.kind not in ("build", "current"):
                continue
            shift = (i+j) % 4
            for group in GROUPS[shift:] + GROUPS[:shift]:
                enriched = group != "G0"
                client = live or Script(project, enriched)
                records.append(follow(project, case, group, snapshots[enriched], client, rates))
    result = dict(mode=mode, checkpoints=checkpoints, records=records, summary=metrics(records))
    if live:
        cfg = live.config
        result.update(model=cfg.model, provider=cfg.provider, effort=cfg.reasoning_effort,
                      protocol="responses" if cfg.uses_responses else "chat", requests=live.sent, rates=rates)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", choices=["pilot", "full"], help="billable, using saved MiniAgent settings")
    parser.add_argument("--rates", type=float, nargs=3, metavar=("CACHED", "INPUT", "OUTPUT"))
    parser.add_argument("--out", type=Path, help="new aggregate and per-case JSON file")
    parser.add_argument("--rescore", type=Path, help="recompute paired summaries offline")
    args = parser.parse_args()
    if args.rescore:
        if args.live or args.out:
            parser.error("--rescore is offline and read-only")
        result = json.loads(args.rescore.read_text(encoding="utf-8"))
        result["summary"] = metrics(result["records"])
    else:
        if args.out and args.out.exists():
            parser.error("Refusing to overwrite a result")
        result = run(args.live or "offline", args.rates)
        if args.out:
            with args.out.open("x", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
    print(json.dumps({"mode": result["mode"], "summary": result["summary"]}, indent=2))


if __name__ == "__main__":
    main()
