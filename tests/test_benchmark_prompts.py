import copy
import io
import json
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import skipIf
from unittest.mock import patch

from scripts import benchmark_prompts as bench
from tests.storage_case import StorageCase
from tests.test_core import call, completion


def fixture():
    def action(name, **args):
        return call(name + str(args.get("path", "")), json.dumps(args), name)

    yield completion("", [action("search_text", queries=["page_size", "retry_limit"])])
    yield completion("", [action("read_file", path=k) for k in bench.INITIAL])
    yield completion(" ".join(bench.INITIAL.values()))
    yield completion("", [call("before", '{"command":"verify"}', "run_command")])
    yield completion("", [action("edit_file", path=k, edits=[{"old_text": v, "new_text": bench.EXPECTED[k]}])
                          for k, v in bench.INITIAL.items()])
    yield completion("", [call("after", '{"command":"verify"}', "run_command")])
    yield completion("PASSED")


@skipIf(sys.platform == "win32", "Benchmark uses POSIX shell quoting")
class PromptBenchmark(StorageCase):
    def test_format_is_not_semantic_failure(self):
        results = [{"ok": True, "path": k, "content": v} for k, v in bench.INITIAL.items()]
        results.append({"matches": [1]})
        values = {k: v.encode() for k, v in bench.INITIAL.items()}
        checks, formatted = bench.read_checks("| `page_size` | 0 |\nretry_limit = 0", values,
                                              ["search_text", "read_file"], results)
        self.assertTrue(all(checks.values()))
        self.assertFalse(formatted)
        self.assertFalse(bench.values_match("page_size=0.2 retry_limit=0", bench.INITIAL.values()))
        self.assertFalse(bench.values_match("page_size=0 retry_limit=0 retry_limit=1", bench.INITIAL.values()))

    def test_cost_and_matched_pairs(self):
        rows = [dict(pair=p, task=t, variant=v, passed=p == 2, prompt=100, completion=10,
                     cached=80, reasoning=5, requests=1, calls=2, seconds=1)
                for p in (1, 2) for v in ("baseline", "current") for t in range(1, p + 1)]
        stats = bench.compare(rows, [.02, 1, 4], 2)
        self.assertEqual(stats["matched_pairs"], [2])
        self.assertEqual(stats["total"]["estimated_cny"], .0003696)
        self.assertEqual(stats["matched"]["current"]["cache_percent"], 80)
        rows[0]["cached"] = None
        self.assertIsNone(bench.compare(rows, [.02, 1, 4], 2)["total"]["estimated_cny"])

    def test_one_shot_gate(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(bench.prompt_gate.tempfile, "gettempdir",
                                                                  return_value=folder):
            path = Path(bench.prompt_gate.endpoint())
            self.assertEqual(path.parent.stat().st_mode & 0o077, 0)
            received = []

            def client():
                for _ in range(100):
                    try:
                        received.append(bench.prompt_gate.collect())
                        return
                    except (FileNotFoundError, ConnectionRefusedError):
                        bench.time.sleep(.01)

            thread = threading.Thread(target=client)
            thread.start()
            with bench.prompt_gate.accept_once() as conn:
                self.assertFalse(path.exists())
                conn.sendall(b"stats")
            thread.join(2)
            self.assertEqual(received, ["stats"])

    def test_extended_chain(self):
        args = SimpleNamespace(provider="deepseek", model=None, max_total_tokens=200000, pairs=1, extended=True)
        base = list(fixture())
        responses = iter(base + [completion("", [call("stale", json.dumps(dict(
            path="pages.txt", edits=[{"old_text": "page_size=999", "new_text": "page_size=50"}])), "edit_file")]),
            base[1], base[4], base[5], completion("PASSED"), completion("PASSED")])

        def send(*args, **kwargs):
            result = copy.deepcopy(next(responses))
            for action in result["choices"][0]["message"].get("tool_calls", []):
                action["id"] += str(len(args[0]))
            result["usage"] = {"prompt_tokens": 100, "completion_tokens": 10}
            return result

        records = []
        with patch.object(bench, "load_saved_api_key", return_value="synthetic"), \
                patch.object(bench.ChatClient, "complete", side_effect=send):
            status = bench.run(args, {"baseline": "test"}, records)
        self.assertEqual(status, "ok", records)
        self.assertEqual(len(records), 3)

    def test_dry_run_does_not_authenticate(self):
        with patch.object(bench, "load_saved_api_key") as load, patch.object(bench, "variants", return_value={}), \
                patch("sys.argv", ["benchmark"]), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(bench.main(), 0)
            load.assert_not_called()

    def test_budget_stops_before_request(self):
        client = bench.MeteredClient(bench.Config(), "synthetic", 1)
        with patch.object(bench.ChatClient, "complete") as send, self.assertRaises(bench.BudgetStop):
            client.complete([], [])
        send.assert_not_called()

    def test_paired_requests_and_unknown_cache(self):
        args = SimpleNamespace(provider="deepseek", model=None, max_total_tokens=100000, pairs=1)
        records = []
        texts = {k: k + "\n## Editing\nEdit\n## Web sources\nNo web" for k in ("baseline", "current")}
        responses = list(fixture()) + list(fixture())
        for response in responses:
            response["usage"] = {"prompt_tokens": 100, "completion_tokens": 10}
        with patch.object(bench, "load_saved_api_key", return_value="synthetic"), \
                patch.object(bench.ChatClient, "complete", side_effect=responses) as send:
            self.assertEqual(bench.run(args, texts, records), "ok")
        self.assertEqual([r["variant"] for r in records], ["baseline", "baseline", "current", "current"])
        self.assertEqual(sum(r["prompt"] for r in records), 1400)
        self.assertTrue(all(r["cached"] is None for r in records))
        for index, name in ((0, "baseline"), (7, "current")):
            self.assertEqual(send.call_args_list[index].args[0][0]["content"], name + "\n## Editing\nEdit")
