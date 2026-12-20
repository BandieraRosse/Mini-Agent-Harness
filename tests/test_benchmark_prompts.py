import io
import json
import sys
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
    yield completion("", [action("replace_text", path=k, old_text=v, new_text=bench.EXPECTED[k])
                          for k, v in bench.INITIAL.items()])
    yield completion("", [call("after", '{"command":"verify"}', "run_command")])
    yield completion("PASSED")


@skipIf(sys.platform == "win32", "Benchmark uses POSIX shell quoting")
class PromptBenchmark(StorageCase):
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
