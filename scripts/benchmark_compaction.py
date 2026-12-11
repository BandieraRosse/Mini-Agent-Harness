"""Run a live read-only checkpoint review with three context strategies.

From the repository root: python -m scripts.benchmark_compaction
Uses the configured key for the official DeepSeek endpoint. Prints usage and
answers for manual scoring. Each successful run makes four billable requests.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

from miniagent.api import ChatClient
from miniagent.budget import estimate_tokens
from miniagent.config import Config, load_api_key
from miniagent.core import Agent
from miniagent.sessions import Session


def run():
    root = Path(__file__).resolve().parents[1]
    config = Config(timeout=60, max_retries=0)
    client = ChatClient(config, load_api_key(config, root))
    with TemporaryDirectory() as directory:
        session = Session(directory, config.provider, config.model, save=False)
        session.append({"role": "user", "content": "Review how session checkpoints survive crashes. "
                        "Cite the write ordering and the exception for incomplete journal lines. Answer in Chinese."})
        for name in ("sessions", "context", "messages", "budget", "responses", "core"):
            path = root / "miniagent" / f"{name}.py"
            session.append({"role": "assistant", "content": f"File inspection: miniagent/{name}.py\n"
                            + path.read_text(encoding="utf-8")})
        session.append({"role": "user", "content": "Finish the requested review in at most 120 words."})
        ui = Mock()
        ui.notice.side_effect = print
        ui.usage.side_effect = print
        agent = Agent(client, session, SimpleNamespace(schemas=[]), [], ui)
        original = agent.request_messages()
        for mode in ("C", "A", "B"):
            started = monotonic()
            if mode == "C":
                agent.compact(force=True)
                if session.data["context_failure"]:
                    raise RuntimeError("Review aborted after fallback")
                messages = agent.request_messages()
            elif mode == "B":
                messages = []
                for message in reversed(original):
                    if estimate_tokens([message, *messages]) > agent.compaction_budgets.target:
                        break
                    messages.insert(0, message)
            else:
                messages = original
            result = client.complete(messages, stream=False)
            print(mode, result["usage"], round(monotonic() - started, 2),
                  result["choices"][0]["message"]["content"], flush=True)


if __name__ == "__main__":
    run()
