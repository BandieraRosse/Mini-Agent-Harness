"""Exercise regex search through read-only tool dispatch and real child processes."""
import json
from pathlib import Path
import subprocess
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

from miniagent.tools import ToolRegistry, regex_worker
from tests.storage_case import StorageCase


class RegexSearchTests(StorageCase):
    def setUp(self):
        super().setUp()
        rg_patch = patch("miniagent.tools.search.detect_rg", return_value=None)
        rg_patch.start()
        self.addCleanup(rg_patch.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cancel = threading.Event()
        self.registry = ToolRegistry(self.root, SimpleNamespace(cancel_event=self.cancel),
                                     self.fail, lambda s: s.replace("SECRET", "[redacted]"), lambda: "read-only")

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())

    def search(self, query, **kwargs):
        return self.registry.execute("search_text", dict(query=query, regex=True, **kwargs))

    def test_schema_and_literal_defaults(self):
        spec = next(s["function"] for s in self.registry.schemas if s["function"]["name"] == "search_text")
        self.assertEqual(spec["parameters"]["properties"]["regex"]["type"], "boolean")
        self.write("a.txt", "token\n[token]\n")
        with patch.object(regex_worker.subprocess, "Popen", side_effect=AssertionError):
            for args in (dict(query="[token]"), dict(queries=["[token]"], regex=False)):
                result = self.registry.execute("search_text", args)
                self.assertEqual([m["line"] for m in result["matches"]], [2])

    def test_invalid_options_and_pattern_in_empty_directory(self):
        for args in (dict(query=""), dict(query="x" * 1025), dict(query="a\nb"), dict(query="a\u2028b"),
                     dict(queries=["a"]), dict(query="a", queries=["b"]), dict(query="x", regex="yes")):
            result = self.registry.execute("search_text", {"regex": True, **args})
            self.assertEqual(result["error_code"], "INVALID_ARGUMENT")
        for pattern in ("[", "x{999999999999999999999}"):
            result = self.search(pattern)
            self.assertEqual(result["error_code"], "INVALID_REGEX")
            self.assertTrue(result["next_action"])
        self.assertEqual(self.search("x" * 1024)["matches"], [])

    def test_unicode_context_filters_and_single_process(self):
        self.write("src/a.py", "SECRET\r\n  async def 中文():\u2028def Foo():\n# def foo():\n")
        self.write("src/b.py", "def foo():\n")
        self.write("src/skip.py", "def foo():")
        self.write("src/b.js", "def foo():")
        self.write("src/.env", "def foo():")
        pattern = r"^\s*(?:async\s+)?def\s+(中文|foo)(?=\()"
        with patch.dict("os.environ", TEST_API_KEY="SECRET"), \
                patch.object(regex_worker.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            result = self.search(pattern, case_sensitive=False, include_glob="src/**/*.py",
                                 exclude_glob="**/skip.py", context_lines=1)
            popen.assert_called_once()
            self.assertNotIn("TEST_API_KEY", popen.call_args.kwargs["env"])
            self.assertNotIn(pattern, popen.call_args.args[0])
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertEqual([(m["path"], m["line"]) for m in result["matches"]],
                         [("src/a.py", 2), ("src/a.py", 3), ("src/b.py", 1)])
        self.assertEqual(result["matches"][0]["context"][0]["text"], "[redacted]")
        self.assertEqual(len(self.search(pattern, path="src/a.py")["matches"]), 1)
        self.assertEqual(self.search(r"SECRET\s+async", path="src/a.py")["matches"], [])
        self.assertEqual(self.search(".", path="src/.env")["error_code"], "PATH_DENIED")

    def test_distinct_line_and_file_paging(self):
        self.write("a", "x x\nx\nx\n")
        self.write("b", "x\nx")
        self.write("c", "x")
        for files_only, expected in ((False, ["a", "a", "a", "b", "b", "c"]), (True, ["a", "b", "c"])):
            paths = []
            while True:
                page = self.search(r"\bx\b", limit=2, offset=len(paths), files_only=files_only)
                paths.extend(page["files"] if files_only else [m["path"] for m in page["matches"]])
                self.assertEqual(page["next_offset"], len(paths))
                if not page["truncated"]:
                    break
                self.assertLess(len(paths), len(expected))
            self.assertEqual(paths, expected)
        self.assertEqual(self.search(".", offset=5000)["matches"], [])

    def test_large_file_and_bounded_page(self):
        self.write("a", "x" * 1500 + "\n" + "\n" * 100000)
        result = self.search(r"^", limit=2)
        self.assertEqual([m["line"] for m in result["matches"]], [1, 2])
        self.assertTrue(result["matches"][0]["line_truncated"])
        self.assertTrue(result["truncated"])
        self.assertEqual(self.search("^$", offset=99999)["matches"][0]["line"], 100001)

    def test_failure_to_start_or_read(self):
        with patch.object(regex_worker.subprocess, "Popen", side_effect=OSError):
            self.assertEqual(self.search(".")["error_code"], "REGEX_WORKER_FAILED")
        with patch.object(regex_worker, "_exchange", side_effect=BrokenPipeError):
            self.assertEqual(self.search(".")["error_code"], "REGEX_WORKER_FAILED")

    def test_timeout_discards_partial_results_and_next_call_works(self):
        self.write("a", "aa")
        self.write("b", "a" * 35 + "!")
        with patch.object(regex_worker, "FILE_SECONDS", 0.15):
            result = self.search(r"^(a+)+$")
        self.assertEqual(result["error_code"], "REGEX_TIMEOUT")
        self.assertNotIn("matches", result)
        with patch.object(regex_worker, "TOTAL_SECONDS", 0):
            self.assertEqual(self.search(".")["error_code"], "REGEX_TIMEOUT")
        self.assertEqual(self.search("^aa$")["matches"][0]["path"], "a")

    def test_cancel_blocked_search_reaps_worker(self):
        self.write("a", "a" * 35 + "!")
        exchange = regex_worker._exchange
        children = []

        def interrupt(process, request):
            if len(request) == 3:
                children.append(process)
                self.cancel.set()
            return exchange(process, request)

        with patch.object(regex_worker, "_exchange", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.search(r"^(a+)+$")
        self.assertIsNotNone(children[0].returncode)
        self.cancel.clear()
        self.assertEqual(self.search("!$")["matches"][0]["line"], 1)
