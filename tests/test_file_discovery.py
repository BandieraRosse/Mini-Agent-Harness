"""Behavioral checks for bounded reads and changes that preserve existing work."""
import json
import errno
import os
from pathlib import Path
import threading
from unittest import mock

from miniagent.tools import (
    MAX_FILE_BYTES,
    MAX_OUTPUT_CHARS,
    READ_FILE_DEFAULT_LIMIT,
    READ_FILE_MAX_OUTPUT_CHARS,
)
from tests.file_tool_case import FileToolCase


class FileDiscoveryTests(FileToolCase):
    def test_read_paging_and_redaction(self):
        original = b"one\r\nSECRET\r\nthree\r\n"
        self.write("sample.txt", original)
        first = self.call("read_file", path="sample.txt", limit=2)
        self.assertTrue(first["ok"])
        self.assertEqual(first["content"], "1: one\n2: [redacted]")
        self.assertNotIn("sha256", first)
        self.assertTrue(first["truncated"])
        second = self.call("read_file", path="sample.txt", offset=first["next_offset"])
        self.assertEqual(second["content"], "3: three")
        self.assertFalse(second["truncated"])

    def test_long_line_can_be_fully_read_in_pages(self):
        content = "a" * (READ_FILE_MAX_OUTPUT_CHARS + 30)
        self.write("long.txt", content)
        first = self.call("read_file", path="long.txt")
        self.assertTrue(first["truncated"])
        self.assertLessEqual(len(first["content"]), READ_FILE_MAX_OUTPUT_CHARS)
        second = self.call("read_file", path="long.txt", offset=first["next_offset"], column=first["next_column"])
        self.assertFalse(second["truncated"])
        self.assertEqual(first["content"][3:] + second["content"][3:], content)

    def test_read_file_default_window_is_48_lines_and_allows_2000(self):
        self.write("many_lines.txt", "".join(f"line-{i}\n" for i in range(1, 701)))
        first = self.call("read_file", path="many_lines.txt")
        self.assertTrue(first["ok"])
        self.assertTrue(first["truncated"])
        self.assertEqual(READ_FILE_DEFAULT_LIMIT, 48)
        self.assertEqual(len(first["content"].splitlines()), READ_FILE_DEFAULT_LIMIT)
        self.assertEqual(first["next_offset"], READ_FILE_DEFAULT_LIMIT + 1)
        bounded = self.call("read_file", path="many_lines.txt", limit=2000)
        self.assertTrue(bounded["truncated"])
        full = self.call("read_file", path="many_lines.txt", limit=2000, max_tokens=4000)
        self.assertGreater(full["next_offset"], bounded["next_offset"])
        self.assertEqual(full["cut_reason"], "tokens")
        rest = self.call("read_file", path="many_lines.txt", limit=2000, offset=full["next_offset"], max_tokens=4000)
        self.assertFalse(rest["truncated"])
        self.assertEqual((full["content"] + "\n" + rest["content"]).splitlines(),
                         [f"{i}: line-{i}" for i in range(1, 701)])
        self.assertEqual(self.call("read_file", path="many_lines.txt", limit=2001)["error_code"], "INVALID_ARGUMENT")

    def test_read_file_token_budget_caps_cjk_and_lists_remaining_markdown_headings(self):
        from miniagent.budget import estimate_tokens
        from miniagent.tools.files import READ_FILE_DEFAULT_MAX_TOKENS, READ_FILE_EXPLICIT_MAX_TOKENS
        body_line = "这是一段密集的中文文档说明内容用于验证阅读令牌预算控制效果并测试分页边界行为。" * 2
        lines = ["# 总体指南", "## 1. 概述"]
        lines.extend(body_line for _ in range(90))
        lines.extend(["```python", "# fenced_comment_not_heading", "```", "## 2. 发布更新", "### 2.1 标签核对"])
        lines.extend(body_line for _ in range(90))
        lines.append("## 3. 故障排查")
        self.write("docs.md", "\n".join(lines) + "\n")
        self.write("code.py", "\n".join(f"# {body_line}" for _ in range(180)) + "\n")

        default_md = self.call("read_file", path="docs.md")
        self.assertTrue(default_md["ok"])
        self.assertTrue(default_md["truncated"])
        self.assertEqual(default_md["next_column"], 0)
        self.assertLessEqual(estimate_tokens(default_md["content"]), READ_FILE_DEFAULT_MAX_TOKENS + 20)
        headings = default_md.get("remaining_headings", [])
        self.assertTrue(any("## 2. 发布更新" in h for h in headings))
        self.assertTrue(any("### 2.1 标签核对" in h for h in headings))
        self.assertTrue(any("## 3. 故障排查" in h for h in headings))
        self.assertFalse(any("fenced_comment_not_heading" in h for h in headings))

        explicit_md = self.call("read_file", path="docs.md", limit=250, max_tokens=4000)
        self.assertTrue(explicit_md["ok"])
        self.assertGreater(len(explicit_md["content"].splitlines()), len(default_md["content"].splitlines()))
        self.assertLessEqual(estimate_tokens(explicit_md["content"]), READ_FILE_EXPLICIT_MAX_TOKENS + 20)

        default_py = self.call("read_file", path="code.py")
        self.assertTrue(default_py["truncated"])
        self.assertNotIn("remaining_headings", default_py)

    def test_read_file_limits_are_independent_and_paginate_redacted_unicode(self):
        from miniagent.budget import estimate_tokens, model_observation
        self.write("long.md", "汉字🙂SECRET" * 950 + "\n" + ("## " + "章" * 80 + "\n") * 30)
        for invalid in (True, 127, 4001, "512"):
            bad = self.call("read_file", path="long.md", max_tokens=invalid)
            self.assertEqual(bad["error_code"], "INVALID_ARGUMENT")
        pieces = []
        column = 0
        for size in (128, 1200, 4000):
            page = self.call("read_file", path="long.md", limit=1, column=column, max_tokens=size)
            self.assertEqual(page["next_offset"], 1)
            self.assertGreater(page["next_column"], column)
            column = page["next_column"]
            pieces.append(page["content"][3:])
            self.assertLessEqual(estimate_tokens(page["content"]), size)
            msg = dict(role="tool", tool_call_id="r", content=json.dumps(page))
            self.assertLessEqual(estimate_tokens(model_observation(msg, "read_file")["content"]), 4000)
        self.assertEqual("".join(pieces), ("汉字🙂[redacted]" * 950)[:column])
        self.write("headings.md", "汉" * 1250 + "\n" + ("## " + "节" * 80 + "\n") * 30)
        page = self.call("read_file", path="headings.md", max_tokens=4000, limit=1)
        msg = dict(role="tool", tool_call_id="r", content=json.dumps(page))
        self.assertEqual(page["next_offset"], 2)
        self.assertLessEqual(estimate_tokens(model_observation(msg, "read_file")["content"]), 4000)

    def test_dense_ascii_read_has_a_second_guard_and_no_paging_gap(self):
        text = "a0" * 5200
        self.write("packed", text)
        column = 0
        parts = []
        while column < len(text):
            page = self.call("read_file", path="packed", column=column, max_tokens=4000)
            self.assertLess(len(page["content"]), 4000)
            parts.append(page["content"][3:])
            if not page["truncated"]:
                break
            self.assertEqual(page["cut_reason"], "tokens")
            self.assertGreater(page["next_column"], column)
            column = page["next_column"]
        self.assertEqual("".join(parts), text)

    def test_search_text_token_budget_default_limit_and_top_files(self):
        from contextlib import nullcontext
        from miniagent.budget import estimate_tokens
        from miniagent.tools.rg_search import SEARCH_DEFAULT_LIMIT, SEARCH_DEFAULT_TOKENS
        self.write("many_ascii.py", "".join(f"hit_token_{i}\n" for i in range(70)))
        dense = "中文命中行内容用于测试搜索令牌预算上限避免单次返回过多上下文内容" * 4
        self.write("doc_a.md", "".join(f"{dense} {i}\n" for i in range(40)))
        self.write("doc_b.md", "".join(f"{dense} {i}\n" for i in range(40)))

        for use_rg in (True, False):
            patcher = mock.patch("miniagent.tools.search.detect_rg", return_value=None) if not use_rg else nullcontext()
            with patcher, self.subTest(use_rg=use_rg):
                ascii_res = self.call("search_text", query="hit_token_")
                self.assertTrue(ascii_res["truncated"])
                self.assertEqual(len(ascii_res["matches"]), SEARCH_DEFAULT_LIMIT)
                self.assertEqual(ascii_res["top_files"], {"many_ascii.py": SEARCH_DEFAULT_LIMIT})

                cjk_res = self.call("search_text", query="中文命中行")
                self.assertTrue(cjk_res["truncated"])
                self.assertLess(len(cjk_res["matches"]), SEARCH_DEFAULT_LIMIT)
                returned_text = "\n".join(f"{m['path']}:{m['text']}" for m in cjk_res["matches"])
                self.assertLessEqual(estimate_tokens(returned_text), SEARCH_DEFAULT_TOKENS + 100)
                self.assertIn("top_files", cjk_res)
                self.assertEqual(sum(cjk_res["top_files"].values()), len(cjk_res["matches"]))

                exact_res = self.call("search_text", query="hit_token_0")
                self.assertFalse(exact_res["truncated"])
                self.assertNotIn("top_files", exact_res)

    def test_redaction_happens_before_page_and_search_excerpt_boundaries(self):
        self.write("read.txt", "a" * (READ_FILE_MAX_OUTPUT_CHARS - 6) + "SECRET")
        first = self.call("read_file", path="read.txt")
        second = self.call("read_file", path="read.txt", offset=first["next_offset"], column=first["next_column"])
        reconstructed = first["content"][3:] + second["content"][3:]
        self.assertNotIn("SECRET", reconstructed)
        self.assertIn("[redacted]", reconstructed)
        self.write("search.txt", "x" * 998 + "SECRET")
        result = self.call("search_text", query="SECRET")
        self.assertNotIn("SE", result["matches"][1]["text"])

    def test_discovery_ignores_generated_secret_and_binary_files(self):
        for name in (".git/config", "build/output.txt", "node_modules/pkg/a.js", ".env", ".deepseek_api_key", "image.png"):
            self.write(name, "needle")
        self.write("src/a.py", "needle\nother\nneedle\n")
        self.write("unknown.bin", b"\x00needle")
        found = self.call("find_files", pattern="*.py")
        self.assertEqual(found["files"], ["src/a.py"])
        result = self.call("search_text", query="needle", limit=1)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["matches"][0]["path"], "src/a.py")
        second = self.call("search_text", query="needle", offset=result["next_offset"])
        self.assertEqual(second["matches"][0]["line"], 3)
        self.assertFalse(second["truncated"])
        listing = self.call("list_directory")
        self.assertFalse(any(item["path"] in {".git", "build", ".env", "image.png"} for item in listing["entries"]))

    def test_session_discovery_and_redaction(self):
        name = ".miniagent/sessions/session.jsonl"
        self.write(name, "needle SECRET")
        self.assertIn({"path": ".miniagent", "type": "directory"}, self.call("list_directory")["entries"])
        self.assertEqual(self.call("find_files", pattern="*.jsonl")["files"], [name])
        self.assertIn("needle [redacted]", self.call("read_file", path=name)["content"])
        self.assertEqual(self.call("search_text", query="needle")["matches"][0]["text"], "needle [redacted]")

    def test_installed_files_and_preferences_are_accessible_except_credentials(self):
        profile = "AppData/Local/MiniAgent"
        release = profile + "/releases/0.4.4-test"
        source = release + "/miniagent/core.py"
        prompt = release + "/miniagent/prompts/instructions.md"
        self.write(source, "def needle(): pass  # SECRET")
        self.write(prompt, "needle")
        self.write(release + "/agent.py", "needle")
        asset = release + "/miniagent/app.js"
        self.write(asset, "needle")
        self.write(profile + "/config.json", "{}")
        private = [profile + "/keys/provider.key", profile + "/keys/token",
                   release + "/miniagent/.env", release + "/miniagent/private.key"]
        for path in private:
            self.write(path, "needle")
        with mock.patch("miniagent.config.user_directory", return_value=self.root / profile):
            listing = self.call("list_directory", path=profile)
            self.assertEqual(listing["entries"], [{"path": profile + "/releases", "type": "directory"},
                                                  {"path": profile + "/config.json", "type": "file"}])
            self.assertIn("[redacted]", self.call("read_file", path=source)["content"])
            self.assertTrue(self.call("read_file", path=prompt)["ok"])
            for base in (".", profile, release):
                expected = {source, prompt, asset, release + "/agent.py"}
                files = expected if base == release else expected | {profile + "/config.json"}
                self.assertEqual(set(self.call("find_files", path=base)["files"]), files)
                hits = self.call("search_text", path=base, query="needle", files_only=True)
                self.assertEqual(set(hits["files"]), expected)
            for path in private:
                self.assertEqual(self.call("read_file", path=path)["error_code"], "PATH_DENIED")
                self.assertEqual(self.call("search_text", path=path, query="needle")["error_code"], "PATH_DENIED")
            self.assertEqual(self.call("list_directory", path=profile + "/keys")["error_code"], "PATH_DENIED")
            self.assertEqual(self.call("write_file", path=profile + "/keys/new", content="x")["error_code"],
                             "PATH_DENIED")
            self.assertTrue(self.call("write_file", path=source + ".py", content="x")["ok"])
            self.assertTrue(self.call("edit_file", path=source, edits=[{"old_text": "pass", "new_text": "x"}])["ok"])

    def test_release_symlinks_cannot_expose_credentials(self):
        key = self.write("profile/keys/test.key", "private")
        folder = self.root / "profile/releases/v1/miniagent"
        folder.mkdir(parents=True)
        try:
            (folder / "alias.py").symlink_to(key)
        except OSError:
            self.skipTest("symlinks unavailable")
        with mock.patch("miniagent.config.user_directory", return_value=self.root / "profile"):
            self.assertEqual(self.call("read_file", path=str(folder / "alias.py"))["error_code"], "PATH_DENIED")
            self.assertEqual(self.call("search_text", query="private")["matches"], [])
            self.assertEqual(self.call("list_directory", path=str(folder))["entries"], [])

    def test_search_continues_after_an_unreadable_subdirectory(self):
        self.write("blocked/private.txt", "needle")
        self.write("readable/public.txt", "needle")
        scandir = os.scandir

        def checked_scandir(path):
            if Path(path) == self.root / "blocked":
                raise PermissionError(errno.EACCES, "Access denied", path)
            return scandir(path)

        with mock.patch("miniagent.tools.search.detect_rg", return_value=None), \
                mock.patch("miniagent.tools.search.os.scandir", side_effect=checked_scandir):
            result = self.call("search_text", query="needle", files_only=True)
            denied = self.call("search_text", query="needle", path="blocked")
        self.assertEqual(result["files"], ["readable/public.txt"])
        self.assertEqual(result["skipped_directories"], 1)
        self.assertEqual(result["skipped_files"], 0)
        self.assertFalse(result["scan_truncated"])
        self.assertEqual(denied["error_code"], "IO_ERROR")

    def test_search_keeps_matches_from_a_directory_at_the_entry_limit(self):
        for index in range(4):
            self.write(f"{index}.txt", "needle")
        with mock.patch("miniagent.tools.search.detect_rg", return_value=None), \
                mock.patch("miniagent.tools.search.MAX_SCAN_ENTRIES", 2):
            result = self.call("search_text", query="needle", files_only=True)
        self.assertEqual(len(result["files"]), 2)
        self.assertEqual(result["files"], sorted(result["files"]))
        self.assertTrue(result["truncated"])
        self.assertTrue(result["scan_truncated"])

    def test_search_prunes_directories_outside_the_glob_prefix(self):
        for index in range(6):
            self.write(f"AppData/cache/{index}.py", "needle")
        self.write("Project/src/main.py", "needle")
        self.write("note", "needle")
        options = dict(query="needle", include_glob=r".\Project\src\**\*.py", files_only=True)
        with mock.patch("miniagent.tools.search.MAX_SCAN_ENTRIES", 5):
            from_root = self.call("search_text", **options)
            from_subdir = self.call("search_text", path="Project/src", **options)
        for result in (from_root, from_subdir):
            self.assertEqual(result["files"], ["Project/src/main.py"])
            self.assertFalse(result["scan_truncated"])
        result = self.call("search_text", query="needle", include_glob="note/**", files_only=True)
        self.assertEqual(result["files"], ["note"])

    def test_search_default_defers_relative_path_conversion_until_a_match(self):
        self.write("miss.txt", "unrelated")
        self.write("hit.txt", "needle")
        with mock.patch("miniagent.tools.search.detect_rg", return_value=None), \
                mock.patch.object(self.registry, "_relative", wraps=self.registry._relative) as relative:
            result = self.call("search_text", query="needle")
        self.assertEqual([row["path"] for row in result["matches"]], ["hit.txt"])
        relative.assert_called_once_with(self.root / "hit.txt")

    def test_search_direct_line_lookup_preserves_numbering_and_pagination(self):
        self.write("mixed.txt", b"before\r\nneedle needle\r\n\nmore\r\nneedle last")
        options = dict(query="needle", path="mixed.txt", limit=1)
        first = self.call("search_text", **options)
        second = self.call("search_text", offset=first["next_offset"], **options)
        self.assertEqual([(page["matches"][0]["line"], page["matches"][0]["text"])
                          for page in (first, second)], [(2, "needle needle"), (5, "needle last")])
        self.assertTrue(first["truncated"])
        self.assertFalse(second["truncated"])

    def test_search_preserves_unicode_casefold_and_line_boundaries(self):
        self.write("unicode.txt", "Straße\u2028weiter")
        options = {"case_sensitive": False, "path": "unicode.txt"}
        result = self.call("search_text", query="STRASSE", **options)
        self.assertEqual([(row["line"], row["text"]) for row in result["matches"]], [(1, "Straße")])
        result = self.call("search_text", query="STRASSE\u2028WEITER", files_only=True, **options)
        self.assertEqual(result["files"], [])
        self.write("special.txt", "before\rneedle\u2028needle\vafter")
        result = self.call("search_text", query="needle", path="special.txt")
        self.assertEqual([(row["line"], row["text"]) for row in result["matches"]],
                         [(2, "needle"), (3, "needle")])

    def test_compact_log_explicit_read_and_search_only(self):
        name = ".miniagent/logs/compact.log"
        from miniagent.storage import ensure_workspace
        path = ensure_workspace(self.root) / "logs/compact.log"
        path.parent.mkdir()
        path.write_text("fallback SECRET", encoding="utf-8")
        self.assertIn("fallback [redacted]", self.call("read_file", path=name)["content"])
        result = self.call("search_text", path=name, query="fallback")
        self.assertEqual(result["matches"][0]["text"], "fallback [redacted]")
        self.assertEqual(self.call("search_text", query="fallback")["matches"], [])
        edit = self.call("edit_file", path=name, edits=[{"old_text": "fallback", "new_text": "changed"}])
        self.assertEqual(edit["error_code"], "PATH_DENIED")
        self.assertEqual(self.call("read_file", path=name + ".bak")["error_code"], "NOT_FOUND")
        path.unlink()
        secret = self.write(".miniagent/sessions/session.json", "private")
        try:
            path.symlink_to(secret)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertEqual(self.call("read_file", path=name)["error_code"], "PATH_DENIED")
        self.assertEqual(self.call("search_text", path=name, query="private")["error_code"], "PATH_DENIED")

    def test_search_rejects_oversized_files_before_opening_them(self):
        with (self.root / "large.log").open("wb") as handle:
            handle.truncate(MAX_FILE_BYTES + 1)
        with mock.patch("miniagent.tools.search.detect_rg", return_value=None), \
                mock.patch.object(Path, "open", side_effect=AssertionError("oversized file opened")):
            result = self.call("search_text", query="needle")
        self.assertEqual(result["matches"], [])
        self.assertEqual(result["skipped_files"], 1)

    def test_output_limits_and_binary_rejection(self):
        self.write("many.txt", ("match " + "a" * 2000 + "\n") * 500)
        result = self.call("search_text", query="match", limit=200)
        self.assertTrue(result["truncated"])
        self.assertLess(len(json.dumps(result)), MAX_OUTPUT_CHARS + 4000)
        self.write("binary", b"hello\0there")
        self.assertFalse(self.call("read_file", path="binary")["ok"])

    def test_find_files_recursive_glob_includes_zero_directory_matches(self):
        names = {"root.py", "src/main.py", "src/pkg/module.py", "src/pkg/deep/leaf.py", "other/test.py"}
        for name in names | {"src/readme.txt"}:
            self.write(name, "content")
        self.assertEqual(set(self.call("find_files", pattern="**/*.py")["files"]), names)
        self.assertEqual(set(self.call("find_files", pattern="src/**/*.py")["files"]),
                         {name for name in names if name.startswith("src/")})
        self.assertEqual(set(self.call("find_files", pattern="*.py")["files"]), names)
        self.assertEqual(self.call("find_files", pattern="./*.py")["files"], ["root.py"])

    def test_find_files_ordinary_wildcards_stay_within_path_components(self):
        for name in ("src/a.py", "src/b.py", "src/long.py", "src/pkg/a.py", "src/pkg/deep/b.py"):
            self.write(name, "content")
        expected = {
            "src/*.py": {"src/a.py", "src/b.py", "src/long.py"},
            "src/?.py": {"src/a.py", "src/b.py"},
            "src/[ab].py": {"src/a.py", "src/b.py"},
            "src/*/?.py": {"src/pkg/a.py"},
            "src/**/[ab].py": {"src/a.py", "src/b.py", "src/pkg/a.py", "src/pkg/deep/b.py"},
        }
        for pattern, paths in expected.items():
            with self.subTest(pattern=pattern):
                self.assertEqual(set(self.call("find_files", pattern=pattern)["files"]), paths)

    def test_search_filters_single_file_context_and_unique_file_paging(self):
        self.write("root.py", b"before\nneedle\nafter SECRET\nneedle\n")
        self.write("src/one.py", b"needle\nneedle\n")
        self.write("src/skip.py", b"needle\n")
        self.write("notes.txt", b"needle\n")
        single = self.call("search_text", query="needle", path="root.py", context_lines=1)
        self.assertEqual([m["line"] for m in single["matches"]], [2, 4])
        self.assertEqual(single["matches"][0]["context"], [
            {"line": 1, "text": "before", "line_truncated": False},
            {"line": 3, "text": "after [redacted]", "line_truncated": False}])
        options = dict(query="needle", include_glob="**/*.py", exclude_glob="**/skip.py", files_only=True, limit=1)
        first = self.call("search_text", **options)
        second = self.call("search_text", offset=first["next_offset"], **options)
        self.assertEqual(first["files"] + second["files"], ["root.py", "src/one.py"])
        self.assertTrue(first["truncated"])
        self.assertFalse(second["truncated"])
        self.assertEqual(second["next_offset"], 2)

    def test_search_context_remains_bounded_and_protected_paths_stay_denied(self):
        self.write("long.py", (("SECRET" * 500 + "needle\n") * 60).encode())
        result = self.call("search_text", query="needle", context_lines=5)
        self.assertTrue(result["truncated"])
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertGreater(result["next_offset"], 0)
        total = sum(len(row["text"]) + sum(len(c["text"]) for c in row["context"]) for row in result["matches"])
        self.assertLessEqual(total, MAX_OUTPUT_CHARS)
        for path in [".env", ".git/config", "provider.key"]:
            denied = self.call("search_text", query="x", path=path, include_glob="*")
            self.assertEqual(denied["error_code"], "PATH_DENIED")
        self.assertEqual(self.call("search_text", query="x", context_lines=-1)["error_code"], "INVALID_ARGUMENT")
        clamped = self.call("search_text", query="needle", context_lines=20)
        self.assertTrue(clamped["ok"])
        self.assertLessEqual(len(clamped["matches"][0]["context"]), 10)
        self.assertTrue(self.call("list_directory", path="")["ok"])
        self.assertTrue(self.call("find_files", path="", pattern="")["ok"])
        self.assertTrue(self.call("search_text", query="needle", path="", include_glob="")["ok"])
        self.assertTrue(self.call("search_text", pattern="needle")["ok"])
        self.assertTrue(self.call("search_text", query="needle", limit=500)["ok"])
        self.assertTrue(self.call("search_text", query="", queries=["needle"])["ok"])
        self.assertTrue(self.call("search_text", queries='["needle"]')["ok"])
        self.assertEqual(self.call("search_text", query="")["error_code"], "INVALID_ARGUMENT")
        self.assertEqual(self.call("search_text", queries="not json")["error_code"], "INVALID_ARGUMENT")
        self.assertEqual(self.call("read_file", path="")["error_code"], "INVALID_ARGUMENT")
        self.assertEqual(self.call("list_directory", path="\x00")["error_code"], "INVALID_ARGUMENT")

    def test_multi_search_paginates_distinct_matches_and_rejects_invalid_terms(self):
        self.write("multi.txt", "Alpha BETA\nunrelated\nbeta\n")
        options = {"queries": ["alpha", "beta", "BETA"], "case_sensitive": False, "limit": 1}
        first = self.call("search_text", **options)
        second = self.call("search_text", offset=first["next_offset"], **options)
        self.assertEqual([page["matches"][0]["line"] for page in (first, second)], [1, 3])
        self.assertFalse(second["truncated"])
        for args in ({}, {"queries": [""]}, {"queries": [1]}, {"query": "x", "queries": ["x"]}):
            self.assertEqual(self.call("search_text", **args)["error_code"], "INVALID_ARGUMENT")

    def test_retired_list_symbols_returns_unknown_tool(self):
        self.write("sample.py", "def run():\n    return 1\n")
        self.assertNotIn("list_symbols", {s["function"]["name"] for s in self.registry.schemas})
        self.assertEqual(self.call("list_symbols", path="sample.py")["error_code"], "UNKNOWN_TOOL")

    def test_search_cancels_during_scan_and_next_call_can_continue(self):
        for index in range(10):
            self.write(f"{index}.py", b"needle\n")
        event = threading.Event()
        self.registry.process_manager.cancel_event = event
        original_read = self.registry._read

        def interrupting_read(path):
            result = original_read(path)
            event.set()
            return result

        with mock.patch("miniagent.tools.search.detect_rg", return_value=None), \
                mock.patch.object(self.registry, "_read", side_effect=interrupting_read) as reader:
            with self.assertRaises(KeyboardInterrupt):
                self.call("search_text", query="needle")
            self.assertEqual(reader.call_count, 1)
        event.clear()
        self.assertEqual(len(self.call("search_text", query="needle")["matches"]), 10)
