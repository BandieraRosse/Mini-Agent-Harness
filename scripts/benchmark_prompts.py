"""Paired prompt comparison on synthetic files. Paid requests require --live."""
import argparse
from contextlib import nullcontext
import math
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
from scripts import prompt_gate
from scripts.prompt_metrics import compare, summarize, values_match

ROOT = Path(__file__).resolve().parents[1]
INITIAL = {name: value.split("=")[0] + "=0" for name, value in EXPECTED.items()}
TASKS = (
    "Search for page_size and retry_limit together, then read both matching files. "
    "Report both current values as key=value. Do not edit or run commands.",
    "Run the literal command verify once to diagnose. Fix page_size to 50 and retry_limit to 3 "
    "using replace_text, preserving file formatting. Run verify again. Reply with PASSED on success.",
)


RECOVERY = ("Both files were reset to zero. Attempt replace_text on pages.txt with old_text='page_size=999' and new_text='page_size=50' "
            "once to exercise stale context. After the expected failure read pages.txt and limits.txt, "
            "replace both assignments with page_size=50 and retry_limit=3 respectively. "
            "Run verify once, poll until complete, and report PASSED on success.")


class RecoveryTools(FixtureTools):
    allowed = FixtureTools.allowed | {"poll_command"}
    force_async = False

    def _run_command(self, command, **kwargs):
        return super()._run_command(command, yield_time_ms=0 if self.force_async else 10000)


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


def read_checks(reply, values, calls, results):
    reads = {r.get("path") for r in results if r.get("ok") and "content" in r}
    return {
        "search": any(r.get("matches") for r in results),
        "reads": reads == set(INITIAL),
        "read_only": not set(calls) - {"search_text", "read_file"},
        "unchanged": all(values[k] == v.encode() for k, v in INITIAL.items()),
        "values": values_match(reply, INITIAL.values()),
    }, all(v in reply for v in INITIAL.values())


def check_task(root, messages, index):
    values = {name: (root / name).read_bytes() for name in INITIAL}
    reply = (messages[-1].get("content") or "") if messages and messages[-1]["role"] == "assistant" else ""
    names = [c["function"]["name"] for m in messages for c in m.get("tool_calls", [])]
    calls = [n if n in RecoveryTools.allowed else "other" for n in names]
    results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    if index == 0:
        checks, formatted = read_checks(reply, values, calls, results)
    else:
        exits = [r.get("exit_code") for r in results if r.get("complete")]
        checks = {"verify": exits == ([1, 0] if index == 1 else [0]),
                  "files": all(values[k] == v.encode() for k, v in EXPECTED.items()),
                  "success_reply": bool(re.search(r"\bPASSED\b", reply, re.I))}
        if index == 2:
            checks.update(recovery=bool(calls and calls[0] == "replace_text" and results
                                        and results[0].get("error_code") == "EDIT_CONFLICT"),
                          reread={r.get("path") for r in results if "content" in r} == set(INITIAL),
                          background=any(r.get("complete") is False for r in results))
        formatted = "PASSED" in reply
    return [k for k, ok in checks.items() if not ok], formatted, calls


def run_pair_member(root, client, redact, text, label, results, pair, extended):
    for name, value in INITIAL.items():
        (root / name).write_text(value, encoding="utf-8")
    config = client.config
    ui = Mock(editor=None, take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))
    session = Session(root, config.provider, config.model, redact=redact, save=False)
    original = prompts.instruction

    def select(name):
        return text if name == "instructions" else original(name)

    with closing(session), ProcessManager(root, ui.approve, redact) as manager, \
            patch.object(prompts, "instruction", select), patch("miniagent.core.INTERACTIVE_WAIT_MS", 10):
        tools = (RecoveryTools if extended else FixtureTools)(root, manager, ui.approve, redact)
        fixed = [{"role": "system", "content": text}]
        agent = Agent(client, session, tools, fixed, ui, max_rounds=9)
        for index, task in enumerate(TASKS + ((RECOVERY,) if extended else ())):
            if index == 2:
                tools.force_async = True
                for name, value in INITIAL.items():
                    (root / name).write_text(value, encoding="utf-8")
            start, count = len(session.messages), len(client.rows)
            before = time.monotonic()
            done = False
            try:
                done = agent.run(task, interactive=True)
            finally:
                failures, formatted, calls = check_task(root, session.messages[start:], index)
                if not done:
                    failures.append("unfinished")
                usage = client.rows[count:]
                results.append(dict(pair=pair, variant=label, task=index + 1, passed=not failures,
                                    failures=failures, format_ok=formatted, sequence=calls,
                                    seconds=round(time.monotonic() - before, 2), requests=len(usage),
                                    calls=len(calls), **summarize(usage)))
            if failures:
                break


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
                run_pair_member(Path(folder), client, Redactor(key), texts[label], label,
                                records, repeat + 1, getattr(args, "extended", False))
            remaining = client.remaining
    return "ok" if all(r["passed"] for r in records) else "fixture_failed"


def report(data):
    print(json.dumps(data))
    fields = ("pair", "variant", "task", "passed", "seconds", "requests", "calls",
              "prompt", "completion", "cached", "reasoning")
    print("| " + " | ".join(fields) + " |")
    print("|" + "---|" * len(fields))
    for row in data["results"]:
        print("| " + " | ".join(str(row[k]) if row[k] is not None else "?" for k in fields) + " |")
    for row in data["results"]:
        if row["failures"] or not row["format_ok"]:
            print(row["pair"], row["variant"], row["task"], row["failures"],
                  "format_ok:", row["format_ok"], " -> ".join(row["sequence"]))
    print("Total estimated CNY:", data["summary"]["total"]["estimated_cny"])
    print("Matched pairs:", data["summary"]["matched_pairs"], "change %:", data["summary"]["change_percent"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="8396d62")
    parser.add_argument("--provider", choices=("deepseek", "openai"), default="deepseek")
    parser.add_argument("--model")
    parser.add_argument("--pairs", type=int, choices=range(1, 21), default=1)
    parser.add_argument("--extended", action="store_true", help="Add stale edit recovery and background verification")
    parser.add_argument("--rates", nargs=3, type=float, metavar=("HIT", "MISS", "OUTPUT"),
                        help="CNY per million tokens (no implicit pricing)")
    parser.add_argument("--serve-once", action="store_true", help="Wait for one local trigger before paid run")
    parser.add_argument("--collect", action="store_true", help="Trigger a preauthorized local run and print results")
    parser.add_argument("--max-total-tokens", type=int, default=150000)
    parser.add_argument("--live", action="store_true", help="Use saved credentials and paid requests")
    args = parser.parse_args()
    if sys.platform == "win32" or args.max_total_tokens < 1:
        parser.error("Requires POSIX and a positive token budget")
    if args.rates and not all(math.isfinite(n) and n >= 0 for n in args.rates):
        parser.error("Expected finite nonnegative prices")
    if args.collect:
        if len(sys.argv) != 2:
            parser.error("--collect accepts no other options")
        try:
            data = json.loads(prompt_gate.collect())
        except (OSError, ValueError):
            print('{"status":"gate_unavailable"}')
            return 1
        report(data)
        return int(data["status"] != "ok")
    if args.serve_once and not args.live:
        parser.error("--serve-once requires --live")
    return execute(args)


def execute(args):
    records = []
    try:
        texts = variants(args.baseline)
        if not args.live:
            print(json.dumps({"live": False, "prompt_estimates": {k: estimate_tokens(v) for k, v in texts.items()}}))
            return 0
        with prompt_gate.accept_once() if args.serve_once else nullcontext() as conn:
            try:
                status = run(args, texts, records)
            except BudgetStop:
                status = "budget_or_usage_stop"
            except Exception as exc:
                status = type(exc).__name__
            data = dict(status=status, results=records, summary=compare(records, args.rates, 2 + args.extended))
            report(data)
            if conn:
                conn.sendall(json.dumps(data).encode())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": type(exc).__name__}))
        return 1
    return int(status != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
