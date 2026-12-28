"""Run a frozen MiniAgent checkout against the local SWE-bench Verified fixtures.

Requires the separate WSL suite (run_benchmark.py, docker_sandbox.py, tasks_20.json)
and its Python environment. No benchmark packages are imported by MiniAgent.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
from importlib.metadata import version
import io
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
from zipfile import ZipFile

if __package__:
    from .discovery import Discovery
else:
    from discovery import Discovery


REVIEW = ("Review your patch against the original issue before handing it back. Inspect the actual diff "
          "and identify the most plausible way the fix could still fail. Try to disprove it with a "
          "focused regression check, including an adjacent case if relevant. Correct concrete defects "
          "and verify any further changes. Keep the original scope and submission rules. If the evidence "
          "supports the current patch, leave it unchanged. Report the checks and remaining uncertainty.")


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def available(suite):
    tasks = json.loads((suite / "tasks_20.json").read_text(encoding="utf-8"))
    images = subprocess.check_output(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                                     text=True).splitlines()
    return {row["instance_id"]: row["image"] for row in tasks if row["image"] in images}


def inside(box, *command):
    return subprocess.run(["docker", "exec", "-w", "/testbed", box.container_id, *command],
                          capture_output=True, timeout=60, check=True).stdout.decode("utf-8")


def prediction(box, base, *, temporary=False):
    # A mid-run snapshot must not change the index the model will inspect.
    git = ["git"]
    if temporary:
        directory = inside(box, "mktemp", "-d").strip()
        git = ["env", f"GIT_INDEX_FILE={directory}/index", "git"]
        inside(box, *git, "read-tree", base)
    inside(box, *git, "add", "-A")
    return inside(box, *git, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary", base)


def save_case(out, iid, row, patch, key):
    if key in patch:
        raise ValueError("Unsafe patch")
    data = dict(row, instance_id=iid, patch_bytes=len(patch.encode()))
    (out / (iid + ".patch")).write_bytes(patch.encode())
    save(out / (iid + ".json"), data)


def call_positions(messages):
    from miniagent.tools.registry import SCHEMAS

    known = {s["function"]["name"] for s in SCHEMAS}
    names = {}
    first_edit = first_check = None
    turns = 0
    for message in messages:
        if message["role"] == "assistant":
            turns += 1
        for call in message.get("tool_calls") or ():
            tool = call["function"]["name"]
            names[call["id"]] = tool if tool in known else "other"
            if first_edit is None and tool in ("write_file", "edit_file"):
                first_edit = turns
            if tool == "run_command" and first_check is None:
                args = call["function"].get("arguments") or ""
                if re.search(r"\b(pytest|runtests|unittest|tox|nosetests)\b", args):
                    first_check = turns
    return names, first_edit, first_check


def metrics(messages, usage):
    from miniagent.budget import parse_observation

    names, first_edit, first_check = call_positions(messages)
    calls, errors, truncated = Counter(), Counter(), Counter()
    for message in messages:
        if message["role"] != "tool":
            continue
        name = names.get(message["tool_call_id"], "other")
        calls[name] += 1
        observation, _ = parse_observation(message["content"])
        if not observation.get("ok"):
            code = str(observation.get("error_code", "unknown"))
            errors[name + "/" + (code if re.fullmatch("[A-Z_]{1,40}", code) else "other")] += 1
        if observation.get("truncated"):
            truncated[name] += 1
    result = {"requests": len(usage), "calls": calls, "errors": errors, "truncated": truncated,
              "first_edit_tool": first_edit, "first_test_command": first_check}
    for name in ("prompt", "completion", "cached", "reasoning"):
        values = [counts[name] for counts in usage]
        result[name] = sum(values) if values and None not in values else None
    return result


def run_agent(box, prompt, config, key, args, *, snapshot=None, probe=None):
    from miniagent.api import ChatClient
    from miniagent.budget import usage_counts
    from miniagent.context import fixed_messages
    from miniagent.core import Agent
    from miniagent.processes import ProcessManager
    from miniagent.security import Redactor
    from miniagent.sessions import Session
    from miniagent.tool_errors import ToolError
    from miniagent.tools import ToolRegistry
    from miniagent.ui import Terminal

    root = box.host_testbed.resolve()
    usage = []
    compression = Counter(compactions=0, fallbacks=0)

    class MeasuredAgent(Agent):
        def _dispatch_calls(self, calls, usage):
            super()._dispatch_calls(calls, usage)
            if probe is not None:
                probe.observe(calls, self.session.messages[-len(calls):])

        def compact(self, *args, **kwargs):
            changed = super().compact(*args, **kwargs)
            if changed:
                compression["compactions"] += 1
                compression["fallbacks"] += int(bool(self.session.data.get("context_failure")))
            return changed

    class LocalTools(ToolRegistry):
        def _allowed(self, name):
            return name not in {"view_image", "list_sessions", "send_message"} and super()._allowed(name)

        def _validate_target(self, candidate, resolved, *, read_only):
            if not resolved.is_relative_to(root):
                raise ToolError("Use repository-relative paths.", "PATH_DENIED")
            super()._validate_target(candidate, resolved, read_only=read_only)

        def _creation_path(self, value):
            target = super()._creation_path(value)
            if not target.is_relative_to(root):
                raise ToolError("Use repository-relative paths.", "PATH_DENIED")
            return target

    class LocalProcesses(ProcessManager):
        def _resolve_cwd(self, cwd):
            path, error = super()._resolve_cwd(cwd)
            if path and not path.is_relative_to(root):
                return None, self._error("Use a repository-relative cwd.", "PATH_DENIED")
            return path, error

    class MeteredClient(ChatClient):
        def complete(self, *args, **kwargs):
            if probe is not None:
                probe.request(args[0])
            result = super().complete(*args, **kwargs)
            usage.append(usage_counts(result.get("usage")))
            if meter := getattr(probe, 'on_usage', None):
                meter(usage[-1])
            return result

    redact = Redactor(key)
    cancel = threading.Event()
    cancel.job_ids = set()

    def attempt(session, steps, *, resume=False):
        ui = Terminal(redact, approval="trust", plain=True)
        ui._write = ui.print = lambda *a, **kw: None
        client = MeteredClient(config, key)
        try:
            with LocalProcesses(root, ui.approve, redact, secrets=(key,)) as processes:
                processes.shell = str(box.container_sh)
                tools = LocalTools(root, processes, ui.approve, redact, lambda: "trust")
                tools.search_enabled = False
                fixed = redact.value(fixed_messages(root))
                fixed[0]["content"] = fixed[0]["content"].split("\n\nWorkspace: ")[0] + (
                    "\n\nWorkspace: /testbed (Linux, Bash, offline). Use repository-relative paths and cwd.")
                if probe is not None:
                    probe.configure(tools, fixed)
                window = {"context_tokens": args.context_tokens} if args.context_tokens else {}
                agent = MeasuredAgent(client, session, tools, fixed, ui, max_rounds=steps, **window)
                ui._cancel_event = client.cancel_event = processes.cancel_event = cancel
                if args.goal:
                    from miniagent import goals
                    # The runner also accepts archived source trees predating model review.
                    legacy = [goals.Options(resume=resume)] if hasattr(goals, "Options") else []
                    goals.pursue(agent, None if resume else prompt, *legacy, interactive=False)
                    return session.data["goal"]["status"]
                complete = agent.run(prompt, interactive=False)
                if complete and snapshot and len(usage) < steps and not cancel.is_set():
                    snapshot(dict(stop=session.data["status"], seconds=round(time.monotonic() - started, 2),
                                  **compression, **metrics(session.messages, usage)))
                    agent.max_rounds = steps - len(usage)
                    agent.run(REVIEW, interactive=False)
                return session.data["status"]
        finally:
            client.close()
            session.close()

    restarted = False
    session = Session(root, config.provider, config.model, save=bool(args.resume_after), redact=redact)
    started = time.monotonic()
    timer = threading.Timer(args.timeout, cancel.set)
    timer.daemon = True
    timer.start()
    try:
        stop = attempt(session, args.resume_after or args.steps)
        if args.resume_after and stop == "paused" and session.data["status"] == "limit":
            restored = Session(root, config.provider, config.model, redact=redact).load(session.data["id"])
            session = restored
            restarted = True
            stop = attempt(session, args.steps - args.resume_after, resume=True)
    except KeyboardInterrupt:
        if not cancel.is_set():
            raise
        stop = "timeout"
    except Exception as exc:
        stop = type(exc).__name__
        if type(getattr(exc, "status", None)) is int:
            stop += f"-{exc.status}"
    finally:
        timer.cancel()
    extra = {}
    if args.resume_after:
        extra = dict(restarted=restarted)
    return {"stop": stop, "seconds": round(time.monotonic() - started, 2), **extra, **compression,
            **metrics(session.messages, usage)}


def reference(suite, box, statement, config, key, args):
    result = suite.run_minisweagent(
        box, statement, base_url=config.base_url, api_key=key, model=config.model,
        reasoning_effort=config.reasoning_effort, max_steps=args.steps,
        max_output_tokens=config.max_tokens, timeout_s=args.timeout, trace_path=None,
    )
    stop = result["stop_reason"]
    if "timeout" in stop or "walltime" in stop:
        stop = "timeout"
    elif stop not in ("completed", "error"):
        stop = "limit"
    return {
        "stop": stop, "seconds": result["wall_seconds"], "requests": result["llm_requests"],
        "calls": result["tool_calls_by_name"], "errors": {}, "truncated": {},
        "prompt": result["total_prompt_tokens"] or None,
        "cached": result["total_cached_tokens"] if result["total_prompt_tokens"] else None,
        "completion": result["total_completion_tokens"] or None,
    }


def evaluate(args, suite, images, config, key, tasks):
    out = args.out

    def solve(iid):
        path = out / (iid + ".json")
        if path.exists():
            return
        print("start", iid, flush=True)
        try:
            with suite.SWEBenchSandbox(images[iid], iid) as box:
                base = inside(box, "git", "rev-parse", "HEAD").strip()
                # Official images add a setup commit after checking out the issue base.
                parents = inside(box, "git", "show", "-s", "--format=%P", "HEAD").split()
                if tasks[iid]["base_commit"] not in [base, *parents]:
                    raise ValueError("Unexpected base")
                if inside(box, "git", "status", "--porcelain"):
                    raise ValueError("Unexpected initial changes")
                statement = tasks[iid]["problem_statement"]
                drafts = []

                def snapshot(record):
                    drafts.append((record, prediction(box, base, temporary=True)))

                if args.reference:
                    row = reference(suite, box, statement, config, key, args)
                else:
                    prompt = suite.TASK_PROMPT_TEMPLATE.format(problem_statement=statement)
                    probe = Discovery() if getattr(args, "discovery", False) else None
                    row = run_agent(box, prompt, config, key, args, snapshot=snapshot if args.review else None,
                                    probe=probe)
                    if probe is not None:
                        row["discovery"] = probe.events
                patch = prediction(box, base)
                if args.review:
                    initial, draft = drafts[0] if drafts else (row, patch)
                    save_case(out / "initial", iid, initial, draft, key)
                    row.update(reviewed=bool(drafts), patch_changed=draft != patch)
                save_case(out, iid, row, patch, key)
                print("done", iid, row["stop"], row["requests"], len(patch.encode()), flush=True)
        except Exception as exc:
            # Exception text can contain response bodies. Report locations only.
            import traceback
            trace = [(Path(t.filename).name, t.lineno) for t in traceback.extract_tb(exc.__traceback__)]
            print("setup/collection failure", iid, type(exc).__name__, trace, flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        list(executor.map(solve, images))
    if any(not (out / (iid + ".json")).exists() for iid in images):
        raise SystemExit("Missing results. Rerun the same group to resume.")


def grade(out, workers):
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    predictions = out / "predictions.jsonl"
    with predictions.open("w", encoding="utf-8") as stream:
        for iid in manifest["instances"]:
            patch = (out / (iid + ".patch")).read_bytes().decode()
            print(json.dumps({"instance_id": iid, "model_name_or_path": "miniagent",
                              "model_patch": patch}), file=stream)
    cmd = [sys.executable, "-m", "swebench.harness.run_evaluation", "--dataset_name",
           "princeton-nlp/SWE-bench_Verified", "--split", "test", "--predictions_path", str(predictions),
           "--run_id", "verified", "--max_workers", str(workers), "--cache_level", "instance",
           "--instance_ids", *manifest["instances"]]
    with (out / "grading.log").open("a", encoding="utf-8") as log:
        subprocess.run(cmd, cwd=out, stdout=log, stderr=subprocess.STDOUT, check=True)
    print("graded", out.name, flush=True)


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--suite", type=Path, default=Path.cwd())
    parser.add_argument("--config", type=Path)
    parser.add_argument("--source", type=Path, help="git archive --format=zip COMMIT miniagent")
    parser.add_argument("--model", default="gpt-6.3-astra")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--api", default="responses", choices=["responses", "chat"])
    parser.add_argument("--steps", type=int, default=50)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--context-tokens", type=int, help="Override MiniAgent's estimated context window")
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--grade", action="store_true")
    parser.add_argument("--discovery", action="store_true", help="Measure first-replay tool sizes in ordinary mode")
    parser.add_argument("--goal", action="store_true", help="Exercise the opt-in goal loop")
    parser.add_argument("--review", action="store_true", help="Review once in the same session, saving both patches")
    parser.add_argument("--resume-after", type=int, metavar="N",
                        help="Pause goal after N work replies and reload from disk")
    parser.add_argument("--reference", action="store_true", help="Use the local mini-SWE-agent adapter")
    args = parser.parse_args()
    if not args.source and not args.grade:
        parser.error("provide a frozen source archive")
    validate(parser, args)
    return parser, args


def validate(parser, args):
    if getattr(args, 'discovery', False) and (args.review or args.goal or args.reference):
        parser.error("--discovery requires ordinary MiniAgent mode")
    if args.review and (args.reference or args.goal):
        parser.error("review requires ordinary MiniAgent mode")
    if args.resume_after is not None and not (args.goal and 0 < args.resume_after < args.steps):
        parser.error("--resume-after needs --goal and a point inside the round budget")
    if args.reference and (args.goal or args.api != "responses" or args.context_tokens is not None):
        parser.error("the reference adapter requires Responses without goal mode or context overrides")
    if args.context_tokens is not None and args.context_tokens <= 16384 + 4096:
        parser.error("the window must leave room for input, 16384 output and 4096 reserved tokens")
    if min(args.steps, args.timeout, args.workers) <= 0:
        parser.error("budgets and workers must be positive")


def save_manifest(args, commit, config, images, template):
    manifest = dict(commit=commit, model=config.model, effort=args.effort, api=args.api, steps=args.steps,
                    timeout=args.timeout, instances=list(images), max_tokens=config.max_tokens,
                    prompt_sha256=hashlib.sha256(template.encode()).hexdigest())
    if getattr(args, 'discovery', False):
        manifest['discovery'] = True
    if args.goal:
        manifest["goal"] = True
    if args.context_tokens:
        manifest["context_tokens"] = args.context_tokens
    if args.resume_after:
        manifest.update(resume_after=args.resume_after)
    if args.reference:
        manifest["harness"] = "mini-swe-agent-" + version("mini-swe-agent")
    if args.review:
        manifest["review_sha256"] = hashlib.sha256(REVIEW.encode()).hexdigest()
    path = args.out / "manifest.json"
    if path.exists() and json.loads(path.read_text(encoding="utf-8")) != manifest:
        raise SystemExit("incompatible run directory")
    save(path, manifest)
    if args.review:
        draft = args.out / "initial"
        draft.mkdir(exist_ok=True)
        save(draft / "manifest.json", {k: v for k, v in manifest.items() if k != "review_sha256"})


def main():
    parser, args = options()
    os.environ.update(HF_HUB_OFFLINE="1", HF_DATASETS_OFFLINE="1")
    args.out = args.out.resolve()
    if args.source:
        solve_all(parser, args)
    if args.grade:
        if args.review:
            grade(args.out / "initial", args.workers)
        grade(args.out, args.workers)


def solve_all(parser, args):
    sys.path.insert(0, str(args.suite.resolve()))
    import run_benchmark as suite
    images = available(args.suite)
    if args.ids:
        images = {iid: images[iid] for iid in args.ids}
    if not images or not all(re.fullmatch(r"[A-Za-z0-9_.-]+__[-\w]+-\d+", iid) for iid in images):
        parser.error("no usable local images")
    args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory() as home, ZipFile(args.source) as archive:
        commit = archive.comment.decode("ascii")
        if not re.fullmatch("[0-9a-f]{40}", commit):
            parser.error("expected a Git archive of a trusted commit")
        archive.extractall(home)
        sys.path.insert(0, home)
        from miniagent.config import Config
        base_url, key, model = suite.resolve_endpoint(args)
        config = Config(provider="openai", model=model, base_url=base_url, api_mode=args.api,
                        reasoning_effort=args.effort, search_mode="auto", max_tokens=16384,
                        thinking_display="off", timeout=min(args.timeout, 180))
        save_manifest(args, commit, config, images, suite.TASK_PROMPT_TEMPLATE)
        if args.reference:
            os.environ["no_proxy"] = urlsplit(base_url).hostname
        tasks = suite.load_verified_map()
        os.environ.update(XDG_CONFIG_HOME=home, XDG_DATA_HOME=home, MINIAGENT_HOME=str(Path(home) / "state"))
        with contextlib.ExitStack() as stack:
            if args.reference:
                # The third-party adapter can print unsanitized model or error text.
                logging.disable(logging.CRITICAL)
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            evaluate(args, suite, images, config, key, tasks)


if __name__ == "__main__":
    main()
