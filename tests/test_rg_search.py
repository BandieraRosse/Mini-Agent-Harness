"""Tests for auto-detected ripgrep search, .gitignore filtering, and UI engine tags."""
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from miniagent.budget import estimate_tokens, model_observation, parse_observation
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.tools import ToolRegistry, rg_search
from tests.storage_case import StorageCase


class RgSearchTests(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cancel = threading.Event()
        self.registry = ToolRegistry(
            self.root, SimpleNamespace(cancel_event=self.cancel),
            self.fail, lambda s: s.replace("SECRET", "[redacted]"), lambda: "read-only",
        )
        rg_search.reset_rg_cache()
        self.addCleanup(rg_search.reset_rg_cache)

    def write(self, path: str, content: str | bytes = ""):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        return target

    def test_detect_rg_respects_override_and_codex_versions(self):
        with mock.patch.dict(os.environ, {"MINIAGENT_RG_PATH": "off"}):
            rg_search.reset_rg_cache()
            self.assertIsNone(rg_search.detect_rg())
        fake_home = self.root / "home"
        exe = "rg.exe" if os.name == "nt" else "rg"
        old_rg = fake_home / ".codex/packages/app-server-daemon/releases/0.178.0/codex-path" / exe
        new_rg = fake_home / ".codex/packages/app-server-daemon/releases/0.179.0/codex-path" / exe
        for item in (old_rg, new_rg):
            item.parent.mkdir(parents=True, exist_ok=True)
            item.write_bytes(b"stub")
        candidates = rg_search._codex_rg_candidates(fake_home)
        self.assertEqual(candidates[:2], [new_rg, old_rg])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MINIAGENT_RG_PATH", None)
            rg_search.reset_rg_cache()
            with mock.patch.object(rg_search.shutil, "which", return_value=None), \
                    mock.patch.object(rg_search, "_codex_rg_candidates", return_value=[new_rg, old_rg]), \
                    mock.patch.object(rg_search, "_probe_rg", side_effect=lambda p: rg_search.RgInfo(p, True)):
                info = rg_search.detect_rg()
            self.assertIsNotNone(info)
            self.assertEqual(info.path, str(new_rg))
            self.assertTrue(info.pcre2)

    def test_python_fallback_respects_gitignore_and_game_binary_suffixes(self):
        self.write(".gitignore", "tmp/**\nbuild-windows/\n*.generated.inc\n!keep/ok.generated.inc\n")
        self.write("tmp/deep/junk.c", "needle")
        self.write("build-windows/out.txt", "needle")
        self.write("src/auto.generated.inc", "needle")
        self.write("keep/ok.generated.inc", "needle")
        self.write("assets/hero.ttex", "needle")
        self.write("assets/mesh.rmesh", "needle")
        self.write("assets/model.glb", "needle")
        self.write("assets/shader.spv", "needle")
        self.write("src/game.c", "int needle = 1;\n")
        with mock.patch("miniagent.tools.search.detect_rg", return_value=None):
            found = self.registry.execute("find_files", {})
            self.assertEqual(found["engine"], "py")
            self.assertEqual(found["files"], [".gitignore", "keep/ok.generated.inc", "src/game.c"])
            hits = self.registry.execute("search_text", {"query": "needle", "files_only": True})
            self.assertEqual(hits["engine"], "py")
            self.assertEqual(hits["files"], ["keep/ok.generated.inc", "src/game.c"])

    def test_nested_checkout_honors_its_own_ignores_even_when_scoped(self):
        if not rg_search.detect_rg():
            self.skipTest("ripgrep is not installed on this machine")
        self.write(".gitignore", "sub/\n")
        self.write("sub/.gitignore", "hidden.txt\n")
        self.write("sub/src/hidden.txt", "needle")
        self.write("sub/src/visible.txt", "needle")
        (self.root / "sub/.git").mkdir()
        registry = ToolRegistry(self.root / "sub", SimpleNamespace(cancel_event=self.cancel), self.fail, str)
        for path in (".", "src"):
            with self.subTest(path=path):
                files = registry.execute("find_files", dict(path=path, pattern="*.txt"))
                self.assertEqual(files["files"], ["src/visible.txt"])
                result = registry.execute("search_text", dict(path=path, query="needle"))
                self.assertEqual([m["path"] for m in result["matches"]], ["src/visible.txt"])

    def test_rg_backend_live_if_available(self):
        info = rg_search.detect_rg()
        if info is None:
            self.skipTest("ripgrep is not installed on this machine")
        self.write(".gitignore", "tmp/**\nbuild-windows/\n")
        self.write("tmp/huge/skip.c", "needle")
        self.write("build-windows/skip.c", "needle")
        self.write("assets/hero.ttex", "needle")
        self.write(".env", "needle SECRET")
        self.write("src/a.c", "first\nneedle SECRET\nthird\n")
        self.write("src/b.c", "def foo():\nneedle\n")
        found = self.registry.execute("find_files", {"pattern": "*.c"})
        self.assertEqual(found["engine"], "rg")
        self.assertEqual(found["files"], ["src/a.c", "src/b.c"])
        result = self.registry.execute("search_text", {"query": "needle", "context_lines": 1})
        self.assertEqual(result["engine"], "rg")
        self.assertEqual([(m["path"], m["line"]) for m in result["matches"]], [("src/a.c", 2), ("src/b.c", 2)])
        self.assertEqual(result["matches"][0]["text"], "needle [redacted]")
        self.assertEqual([c["line"] for c in result["matches"][0]["context"]], [1, 3])
        # Lookahead regex works via PCRE2 or fallback.
        regex_res = self.registry.execute("search_text", {"query": r"def\s+foo(?=\()", "regex": True})
        self.assertTrue(regex_res["ok"])
        self.assertEqual([m["path"] for m in regex_res["matches"]], ["src/b.c"])
        # Invalid regex raises INVALID_REGEX.
        bad = self.registry.execute("search_text", {"query": "[", "regex": True})
        self.assertEqual(bad["error_code"], "INVALID_REGEX")

    def test_long_hit_projects_a_readable_redacted_column_on_both_engines(self):
        line = "SECRET" + "🙂汉ß" * 450 + "target42 SECRET" + "尾" * 600
        self.write("a.txt", "head\r\n".encode() + line.encode() + b"\r\n")
        redacted = line.replace("SECRET", "[redacted]")
        for engine in (None, rg_search.detect_rg()):
            for terms in ({"query": "target42"}, {"queries": ["尾", "target42"]},
                          {"query": r"target\d+", "regex": True},
                          {"query": "TARGET42", "case_sensitive": False}):
                with self.subTest(rg=bool(engine), terms=terms), \
                        mock.patch("miniagent.tools.search.detect_rg", return_value=engine):
                    result = self.registry.execute("search_text", terms)
                    self.assertEqual(result["engine"], "rg" if engine else "py")
                    hit, = result["matches"]
                    self.assertEqual(hit["line"], 2)
                    self.assertTrue(hit["line_truncated"])
                    self.assertIn("target42 [redacted]", hit["text"])
                    self.assertTrue(redacted.startswith(hit["text"], hit["column"]))
                    self.assertLessEqual(estimate_tokens(hit["text"]), 160)
                    read = self.registry.execute("read_file", dict(path="a.txt", offset=2, column=hit["column"]))
                    self.assertTrue(read["content"].startswith("2: " + hit["text"]))
                    msg = dict(role="tool", tool_call_id="s", content=json.dumps(result))
                    projected = model_observation(msg, "search_text")["content"]
                    self.assertIn(f"2: [column {hit['column']}]", projected)
                    self.assertNotIn("SECRET", projected)

    def test_adjacent_hits_take_precedence_over_shorter_context(self):
        self.write("mixed", "x" * 500 + "\n" + ("hit" + "x" * 400 + "\n") * 2)
        result = self.registry.execute("search_text", dict(query="hit", context_lines=1))
        msg = dict(role="tool", tool_call_id="s", content=json.dumps(result))
        _, body = parse_observation(model_observation(msg, "search_text")["content"])
        self.assertEqual(body.count("[truncated]"), 1)
        self.assertEqual(body.count("hit" + "x" * 400), 2)

    def test_large_limit_cannot_bypass_search_budget_or_lose_page_boundaries(self):
        self.write("dense.md", ("首" * 1100 + "needle\n") * 27)
        for engine in (None, rg_search.detect_rg()):
            with self.subTest(rg=bool(engine)), mock.patch("miniagent.tools.search.detect_rg", return_value=engine):
                lines = []
                while len(lines) < 27:
                    result = self.registry.execute("search_text", dict(query="needle", limit=200, offset=len(lines)))
                    self.assertTrue(result["matches"])
                    lines.extend(hit["line"] for hit in result["matches"])
                    self.assertEqual(result["next_offset"], len(lines))
                    self.assertEqual(result["truncated"], len(lines) < 27)
                    if result["truncated"]:
                        self.assertEqual(result["cut_reason"], "output_budget")
                    msg = dict(role="tool", tool_call_id="s", content=json.dumps(result))
                    self.assertLessEqual(estimate_tokens(model_observation(msg, "search_text")["content"]), 1600)
                self.assertEqual(lines, list(range(1, 28)))

    def test_dense_file_keeps_context_and_has_more_across_pages(self):
        self.write("repeat.txt", "hit\n" * 99 + "end\n")
        for offset in (0, 20, 79, 80, 99):
            args = dict(query="hit", offset=offset, context_lines=2)
            with self.subTest(offset=offset):
                actual = self.registry.execute("search_text", args)
                with mock.patch("miniagent.tools.search.detect_rg", return_value=None):
                    expected = self.registry.execute("search_text", args)
                self.assertEqual(actual["matches"], expected["matches"])
                self.assertEqual(actual["next_offset"], min(99, offset + 20))
                self.assertEqual(actual["truncated"], offset < 79)

    def test_presentation_and_budget_for_search_engine(self):
        for engine, label in (("rg", "rg (ripgrep)"), ("py", "Python")):
            record = ToolRecord("search_text", {"query": "needle"}, {"ok": True, "matches": [], "engine": engine})
            summary = "".join(t for _, t in tool_fragments(record, False))
            detail = "".join(t for _, t in tool_fragments(record, True))
            self.assertIn(f"· {engine} · 0 matches returned", summary)
            self.assertIn(label, detail)
        msg = {"role": "tool", "tool_call_id": "1",
               "content": json.dumps({"ok": True, "files": ["a.c"], "truncated": False, "engine": "rg"})}
        projected, body = parse_observation(model_observation(msg, "find_files")["content"])
        self.assertNotIn("engine", projected)
        self.assertEqual(body, "a.c")


if __name__ == "__main__":
    unittest.main()
