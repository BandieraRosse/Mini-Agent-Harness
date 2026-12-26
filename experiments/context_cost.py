"""Time one real Agent.run with a synthetic read history and a local fake model."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
import time
from zipfile import ZipFile


def history(count, stride):
    yield {"role": "user", "content": "Investigate the configuration loader."}
    for i in range(count):
        path, cid = f"module_{i % 8}.py", f"call_{i}"
        offset = 1 + stride * (i // 8)
        args = json.dumps({"path": path, "offset": offset, "limit": 64})
        call = {"type": "function", "id": cid, "function": {"name": "read_file", "arguments": args}}
        yield {"role": "assistant", "content": None, "tool_calls": [call]}
        body = "\n".join(f"{n}:     return settings.get('item_{n}', default)  # 配置" for n in range(offset, offset + 64))
        result = {"ok": True, "path": path, "content": body, "truncated": True, "next_offset": offset + 64}
        yield {"role": "tool", "tool_call_id": cid, "content": json.dumps(result, ensure_ascii=False)}
    yield {"role": "assistant", "content": "Inspected files.", "phase": "final_answer"}


def measure(root, api, count, repeats, stride):
    from miniagent.config import Config
    from miniagent.core import Agent
    from miniagent.processes import ProcessManager
    from miniagent.prompts import instruction
    from miniagent.security import Redactor
    from miniagent.sessions import Session
    from miniagent.tools import ToolRegistry
    from miniagent.ui import Terminal

    class LocalClient:
        config = Config(provider="openai", model="test", base_url="https://example.invalid", api_mode=api)

        def complete(self, messages, tools, **kwargs):
            self.request = (messages, tools)
            reply = {"role": "assistant", "content": "Verified.", "phase": "final_answer"}
            return {"choices": [{"message": reply, "finish_reason": "stop"}],
                    "usage": {"input_tokens": 100000, "output_tokens": 4}}

    redact = Redactor()
    ui = Terminal(redact, plain=True)
    ui._write = ui.print = lambda *a, **kw: None
    fixed = [{"role": "system", "content": instruction("instructions")}]
    elapsed, digests = [], set()
    with ProcessManager(root, ui.approve, redact) as processes:
        for _ in range(repeats + 1):
            client = LocalClient()
            session = Session(root, "openai", "test", save=False, redact=redact)
            session.messages.extend(history(count, stride))
            tools = ToolRegistry(root, processes, ui.approve, redact, lambda: "trust")
            agent = Agent(client, session, tools, fixed, ui)
            start = time.process_time_ns()
            done = agent.run("Summarize what was verified.", interactive=False)
            elapsed.append((time.process_time_ns() - start) / 1e6)
            if not done or len(client.request[0]) < 2 * count:
                raise RuntimeError("Expected a complete, uncompacted turn")
            raw = json.dumps(client.request, ensure_ascii=False).encode()
            digests.add(hashlib.sha256(raw).hexdigest())
            session.close()
    if len(digests) != 1:
        raise RuntimeError("Unstable request")
    return dict(api=api, reads=count, stride=stride, repeats=repeats, median_cpu_ms=round(median(elapsed[1:]), 3),
                request_sha256=digests.pop(), request_bytes=len(raw))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="trusted git archive of miniagent (default working tree)")
    parser.add_argument("--repeats", type=int, default=15)
    parser.add_argument("--stride", type=int, choices=range(1, 65), default=64, metavar="LINES",
                        help="step between 64-line reads of each file, e.g. 16 for 75%% overlap")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        commit = "worktree"
        if args.source:
            with ZipFile(args.source) as archive:
                archive.extractall(root)
                commit = archive.comment.decode("ascii")
            sys.path.insert(0, tmp)
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        for api in ("chat", "responses"):
            for count in (10, 100):
                stats = measure(root, api, count, args.repeats, args.stride)
                print(json.dumps(dict(commit=commit, python=sys.version.split()[0], **stats)), flush=True)


if __name__ == "__main__":
    main()
