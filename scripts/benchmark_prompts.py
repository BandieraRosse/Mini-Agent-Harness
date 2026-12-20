"""Paired prompt comparison on synthetic files. Paid requests require --live."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from unittest.mock import Mock, patch

from miniagent import prompts
from miniagent.api import ChatClient
from miniagent.budget import estimate_tokens, usage_counts
from miniagent.config import Config, load_saved_api_key
from miniagent.core import Agent
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session
from scripts.benchmark_turns import EXPECTED, FixtureTools

ROOT = Path(__file__).resolve().parents[1]
INITIAL = {name: value.split("=")[0] + "=0" for name, value in EXPECTED.items()}
TASKS = (
    "Search for page_size and retry_limit together, then read both matching files. "
    "Report both current values as key=value. Do not edit or run commands.",
    "Run the literal command verify once to diagnose. Fix page_size to 50 and retry_limit to 3 "
    "using replace_text, preserving file formatting. Run verify again. Reply with PASSED on success.",
)


class BudgetStop(Exception):
    pass


class MeteredClient(ChatClient):
    def __init__(self, config, key, budget):
        super().__init__(config, key)
        self.remaining = budget
        self.rows = []

    def complete(self, messages, tools=None, **kwargs):
        reserve = estimate_tokens(self._payload(messages, tools, True)) + self.config.max_tokens
        if reserve > self.remaining:
            raise BudgetStop
        try:
            response = super().complete(messages, tools, **kwargs)
        except Exception:
            self.remaining = 0
            raise
        row = usage_counts(response.get("usage"))
        self.rows.append(row)
        if row["prompt"] is None or row["completion"] is None:
            self.remaining = 0
        else:
            self.remaining -= row["prompt"] + row["completion"]
        return response


def summarize(rows):
    result = {}
    for key in ("prompt", "completion", "cached", "reasoning"):
        values = [row[key] for row in rows]
        result[key] = sum(values) if values and None not in values else None
    return result


def check_task(root, messages, index):
    values = {name: (root / name).read_bytes() for name in INITIAL}
    reply = messages[-1].get("content") or ""
    calls = Counter(c["function"]["name"] for m in messages for c in m.get("tool_calls", []))
    results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    if index == 0:
        reads = {r.get("path") for r in results if r.get("ok") and "content" in r}
        passed = (any(r.get("matches") for r in results) and reads == set(INITIAL)
                  and not set(calls) - {"search_text", "read_file"}
                  and all(v in reply and values[k] == v.encode() for k, v in INITIAL.items()))
    else:
        checks = [r.get("exit_code") for r in results if r.get("complete")]
        passed = (checks == [1, 0] and "PASSED" in reply
                  and all(values[k] == v.encode() for k, v in EXPECTED.items()))
    return passed, sum(calls.values())


def run_pair_member(root, client, redact, text, label):
    for name, value in INITIAL.items():
        (root / name).write_text(value, encoding="utf-8")
    config = client.config
    ui = Mock(editor=None, take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))
    session = Session(root, config.provider, config.model, redact=redact, save=False)
    results = []
    original = prompts.instruction

    def select(name):
        return text if name == "instructions" else original(name)

    with closing(session), ProcessManager(root, ui.approve, redact) as manager, \
            patch.object(prompts, "instruction", select), patch("miniagent.core.INTERACTIVE_WAIT_MS", 10):
        tools = FixtureTools(root, manager, ui.approve, redact)
        fixed = [{"role": "system", "content": text}]
        agent = Agent(client, session, tools, fixed, ui, max_rounds=9)
        for index, task in enumerate(TASKS):
            start, count = len(session.messages), len(client.rows)
            before = time.monotonic()
            done = agent.run(task, interactive=True)
            passed, calls = check_task(root, session.messages[start:], index)
            usage = client.rows[count:]
            results.append(dict(variant=label, task=index + 1, passed=bool(done and passed),
                                seconds=round(time.monotonic() - before, 2), requests=len(usage),
                                calls=calls, **summarize(usage)))
            if not done or not passed:
                break
    return results


def variants(revision):
    if not re.fullmatch("[0-9a-f]{7,40}", revision):
        raise ValueError("Expected a Git commit hash")
    baseline = subprocess.check_output(
        ["git", "show", revision + ":miniagent/prompts/instructions.md"], cwd=ROOT,
        encoding="utf-8", stderr=subprocess.DEVNULL).rstrip()
    return {"baseline": baseline, "current": prompts.instruction("instructions")}


def run(args, texts, records):
    config = Config(provider=args.provider, model=args.model, max_tokens=4096, timeout=60, max_retries=0)
    key = load_saved_api_key(config, ROOT, import_legacy=False)
    if not key:
        return "missing_saved_key"
    remaining = args.max_total_tokens
    for repeat in range(args.pairs):
        for label in list(texts)[::1 if repeat % 2 == 0 else -1]:
            client = MeteredClient(config, key, remaining)
            with tempfile.TemporaryDirectory() as folder:
                rows = run_pair_member(Path(folder), client, Redactor(key), texts[label], label)
            records.extend(dict(pair=repeat + 1, **row) for row in rows)
            remaining = client.remaining
    return "ok" if all(r["passed"] for r in records) else "fixture_failed"


def report(status, records):
    print(json.dumps(dict(status=status, results=records)))
    fields = ("pair", "variant", "task", "passed", "seconds", "requests", "calls",
              "prompt", "completion", "cached", "reasoning")
    print("| " + " | ".join(fields) + " |")
    print("|" + "---|" * len(fields))
    for row in records:
        print("| " + " | ".join(str(row[k]) if row[k] is not None else "?" for k in fields) + " |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="8396d62")
    parser.add_argument("--provider", choices=("deepseek", "openai"), default="deepseek")
    parser.add_argument("--model")
    parser.add_argument("--pairs", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--max-total-tokens", type=int, default=150000)
    parser.add_argument("--live", action="store_true", help="Use saved credentials and paid requests")
    args = parser.parse_args()
    if sys.platform == "win32" or args.max_total_tokens < 1:
        parser.error("Requires POSIX and a positive token budget")
    records = []
    try:
        texts = variants(args.baseline)
        if not args.live:
            print(json.dumps({"live": False, "prompt_estimates": {k: estimate_tokens(v) for k, v in texts.items()}}))
            return 0
        status = run(args, texts, records)
    except BudgetStop:
        status = "budget_or_usage_stop"
    except Exception as exc:
        # Never print provider bodies, headers, model output or exception text.
        status = type(exc).__name__
    report(status, records)
    return int(status != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
