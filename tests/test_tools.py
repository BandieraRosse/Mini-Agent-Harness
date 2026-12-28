"""Behavioral checks for bounded reads and changes that preserve existing work."""
import json
import errno
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from tests.storage_case import StorageCase
from unittest import mock

from miniagent.tools import (
    MAX_FILE_BYTES,
    MAX_OUTPUT_CHARS,
    READ_FILE_DEFAULT_LIMIT,
    READ_FILE_MAX_OUTPUT_CHARS,
    ToolRegistry,
)


class FakeProcesses:
    def run(self, **kwargs):
        return {"ok": True, "called": "run", **kwargs}

    def poll(self, job_id, offset=0, **kwargs):
        return {"ok": True, "called": "poll", "job_id": job_id, "offset": offset, **kwargs}

    def cancel(self, job_id):
        return {"ok": True, "called": "cancel", "job_id": job_id}

    def close(self):
        pass


class ToolTests(StorageCase):
    def test_edit_file_multi_edits_matching_and_ambiguity(self):
        target = self.write("a.txt", b"unrelated\r\nfirst  \r\nold\r\nlast\r\nfooter\r\n")
        result = self.call("edit_file", path="a.txt", edits=[
            {"old_text": "first\nold\nlast", "new_text": "first\nnew\nlast"},
            {"old_text": "footer", "new_text": "bottom"},
        ])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["edits_applied"], 2)
        self.assertEqual(target.read_bytes(), b"unrelated\r\nfirst\r\nnew\r\nlast\r\nbottom\r\n")
        self.assertEqual(len(self.approvals), 1)
        self.write("a.txt", b"same\nsame\n")
        ambiguous = self.call("edit_file", path="a.txt", edits=[{"old_text": "same", "new_text": "changed"}])
        self.assertEqual(ambiguous["error_code"], "EDIT_CONFLICT")
        self.assertEqual(ambiguous["candidate_lines"], [1, 2])
        self.assertEqual(target.read_bytes(), b"same\nsame\n")

    def test_retired_edit_tools_return_unknown_tool(self):
        self.write("a.txt", b"old\n")
        for legacy in ("create_file", "replace_text", "apply_patch", "repair_patch"):
            with self.subTest(tool=legacy):
                result = self.call(legacy, path="a.txt")
                self.assertEqual(result["error_code"], "UNKNOWN_TOOL")
                self.assertFalse(result["ok"])

    def test_approval_time_external_edit_is_preserved(self):
        target = self.write("a.txt", b"old\n")

        def approve(*args):
            target.write_bytes(b"user changed\n")
            return True

        self.registry.approve = approve
        result = self.call("edit_file", path="a.txt", edits=[{"old_text": "old", "new_text": "agent"}])
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertEqual(target.read_bytes(), b"user changed\n")

    def setUp(self):
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.approvals = []
        self.registry = ToolRegistry(self.root, FakeProcesses(), self.approve, lambda text: text.replace("SECRET", "[redacted]"))

    def approve(self, kind, detail):
        self.approvals.append((kind, detail))
        return True

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def call(self, name, **arguments):
        return self.registry.execute(name, arguments)

    def test_plan_disabled_by_default_even_with_profile_allowlist(self):
        self.registry.profile = {"tools": ["update_plan"]}
        self.assertNotIn("update_plan", [s["function"]["name"] for s in self.registry.schemas])
        result = self.call("update_plan", plan=[dict(step="定位", status="pending")])
        self.assertEqual(result["error_code"], "PERMISSION_DENIED")

    def test_plan_is_serial_read_only_and_respects_profile(self):
        self.registry.update_plan_enabled = True
        self.registry.permission_mode = lambda: "read-only"
        plan = [dict(step="定位", status="completed"), dict(step="查证", status="in_progress")]
        self.assertIn("update_plan", [s["function"]["name"] for s in self.registry.schemas])
        self.assertNotIn("update_plan", self.registry.parallel_safe)
        self.assertEqual(self.call("update_plan", plan=plan, explanation=None),
                         dict(ok=True, completed=1, total=2))
        self.assertEqual(self.approvals, [])
        self.registry.profile = {"tools": ["read_file"]}
        self.assertNotIn("update_plan", [s["function"]["name"] for s in self.registry.schemas])
        self.assertEqual(self.call("update_plan", plan=plan)["error_code"], "PERMISSION_DENIED")

    def test_plan_rejects_inconsistent_or_unbounded_steps(self):
        self.registry.update_plan_enabled = True
        active = dict(step="定位", status="in_progress")
        for plan in ([], [None], [active, active], [dict(active, status="done")],
                     [dict(active, step="  ")], [dict(active, step="x" * 161)],
                     [dict(active, command="test")], [dict(step="a")],
                     [dict(active, status="pending")] * 13):
            with self.subTest(plan=plan):
                self.assertEqual(self.call("update_plan", plan=plan)["error_code"], "INVALID_ARGUMENT")
        self.assertEqual(self.call("update_plan", plan=[active], explanation="x" * 401)["error_code"],
                         "INVALID_ARGUMENT")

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

    def test_replace_requires_unique_match(self):
        path = self.write("sample.txt", "one one\n")
        result = self.call("edit_file", path="sample.txt", edits=[{"old_text": "one", "new_text": "two"}])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertIn("multiple", result["error"])
        self.assertEqual(path.read_text(), "one one\n")
        path.write_text("changed\n")
        result = self.call("edit_file", path="sample.txt", edits=[{"old_text": "changed", "new_text": "two"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(path.read_text(), "two\n")
        self.assertEqual(len(self.approvals), 1)
        self.assertNotIn("sha256", result["files"][0])

    def test_replace_preserves_crlf_permissions_and_unrelated_text(self):
        path = self.write("sample.txt", b"keep\r\nold\r\nlast\r\n")
        if os.name != "nt":
            path.chmod(0o751)
        original_mode = stat.S_IMODE(path.stat().st_mode)
        result = self.call("edit_file", path="sample.txt", edits=[{"old_text": "old\n", "new_text": "new\nextra\n"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(path.read_bytes(), b"keep\r\nnew\r\nextra\r\nlast\r\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), original_mode)
        self.assertEqual(self.approvals[0][0], "file")
        self.assertIn("+new", self.approvals[0][1])

    def test_overlapping_matches_are_ambiguous(self):
        path = self.write("overlap.txt", "aaa")
        result = self.call("edit_file", path="overlap.txt", edits=[{"old_text": "aa", "new_text": "b"}])
        self.assertFalse(result["ok"])
        self.assertEqual(path.read_bytes(), b"aaa")

    def test_edit_file_rejects_overlapping_or_nested_edits_atomically(self):
        path = self.write("overlap.txt", "alpha\nbeta\ngamma\n")
        result = self.call("edit_file", path="overlap.txt", edits=[
            {"old_text": "alpha\nbeta", "new_text": "A\nB"},
            {"old_text": "beta\ngamma", "new_text": "B\nG"},
        ])
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertFalse(result["files_modified"])
        self.assertIn("overlap", result["error"])
        self.assertEqual(path.read_bytes(), b"alpha\nbeta\ngamma\n")
        self.assertEqual(self.approvals, [])

    def test_edit_file_empty_file_and_shorthand_compatibility(self):
        empty = self.write("empty.txt", "")
        res = self.call("edit_file", path="empty.txt", edits=[{"old_text": "x", "new_text": "y"}])
        self.assertEqual(res["error_code"], "EDIT_CONFLICT")
        self.assertIn("write_file", res["error"])
        # write_file overwrites zero-byte files directly without special flags.
        written = self.call("write_file", path="empty.txt", content="hello\nworld\n")
        self.assertTrue(written["ok"], written)
        self.assertFalse(written["created"])
        self.assertEqual(empty.read_text(), "hello\nworld\n")
        # Shorthand top-level {path, old_text, new_text} and stringified JSON edits.
        short = self.call("edit_file", path="empty.txt", old_text="hello", new_text="hi")
        self.assertTrue(short["ok"], short)
        stringified = self.call("edit_file", path="empty.txt",
                                edits=json.dumps([{"old_text": "world", "new_text": "earth"}]))
        self.assertTrue(stringified["ok"], stringified)
        self.assertEqual(empty.read_text(), "hi\nearth\n")

    def test_file_edit_approval_denial_has_no_effect(self):
        path = self.write("sample.txt", "old\n")
        self.registry.approve = lambda *_: False
        result = self.call("edit_file", path="sample.txt", edits=[{"old_text": "old", "new_text": "new"}])
        self.assertFalse(result["ok"])
        self.assertTrue(result["declined"])
        self.assertEqual(path.read_bytes(), b"old\n")
        result = self.call("write_file", path="sample.txt", content="new\n")
        self.assertFalse(result["ok"])
        self.assertTrue(result["declined"])
        self.assertEqual(path.read_bytes(), b"old\n")
        self.assertEqual(list(self.root.glob(".miniagent-edit-*")), [])

    def test_write_file_creates_overwrites_and_honors_approval_denial(self):
        existing = self.write("existing.txt", "mine\n")
        if os.name != "nt":
            existing.chmod(0o751)
        original_mode = stat.S_IMODE(existing.stat().st_mode)
        result = self.call("write_file", path="existing.txt", content="new\n")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["changed"])
        self.assertFalse(result["created"])
        self.assertEqual(existing.read_text(), "new\n")
        self.assertEqual(stat.S_IMODE(existing.stat().st_mode), original_mode)
        # Writing identical content is a no-op without approval.
        self.approvals.clear()
        same = self.call("write_file", path="existing.txt", content="new\n")
        self.assertTrue(same["ok"])
        self.assertFalse(same["changed"])
        self.assertEqual(self.approvals, [])
        self.registry.approve = lambda *_: False
        result = self.call("write_file", path="nested/new.txt", content="new")
        self.assertFalse(result["ok"])
        self.assertTrue(result["declined"])
        self.assertFalse((self.root / "nested").exists())
        self.registry.approve = self.approve
        result = self.call("write_file", path="nested/new.txt", content="new")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["created"])
        self.assertEqual((self.root / "nested/new.txt").read_text(), "new")

    def test_external_creation_paths_approval_and_conflict(self):
        with tempfile.TemporaryDirectory(dir=self.root.parent) as directory:
            outside = Path(directory).resolve()
            target = outside / "sub" / "new"
            self.registry.approve = mock.Mock(return_value=False)
            self.assertFalse(self.call("write_file", path=str(target), content="no")["ok"])
            self.assertIn(str(target), self.registry.approve.call_args.args[1])
            self.assertFalse(target.parent.exists())
            self.registry.approve = self.approve
            result = self.call("write_file", path=f"../{outside.name}/sub/new", content="yes")
            self.assertEqual(result["path"], str(target))
            overwrite = self.call("write_file", path=str(target), content="updated")
            self.assertTrue(overwrite["ok"], overwrite)
            self.assertEqual(target.read_text(), "updated")
            with mock.patch.dict(os.environ, HOME=str(outside), USERPROFILE=str(outside)):
                self.assertTrue(self.call("write_file", path="~/another", content="ok")["ok"])
                self.assertTrue((outside / "another").exists())
            self.assertFalse(self.call("write_file", path=str(outside / ".env"), content="x")["ok"])

    def test_symlink_retarget_during_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            link = self.root / "dirlink"
            try:
                link.symlink_to(directory, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
            def replace(*_):
                link.unlink()
                link.symlink_to(self.root, target_is_directory=True)
                return True
            self.registry.approve = replace
            result = self.call("write_file", path="dirlink/new", content="data")
            self.assertEqual(result["error_code"], "EDIT_CONFLICT")
            self.assertFalse((self.root / "new").exists())

    def test_create_rechecks_concurrent_creation(self):
        def concurrent_create(kind, detail):
            self.write("new.txt", "user content")
            return True
        self.registry.approve = concurrent_create
        result = self.call("write_file", path="new.txt", content="agent content")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertEqual((self.root / "new.txt").read_text(), "user content")

    def test_write_file_overwrite_rechecks_concurrent_change(self):
        target = self.write("exist.txt", "v1\n")
        def concurrent_edit(kind, detail):
            target.write_text("v2\n")
            return True
        self.registry.approve = concurrent_edit
        result = self.call("write_file", path="exist.txt", content="agent\n")
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertEqual(target.read_text(), "v2\n")

    def test_create_without_os_link(self):
        original = getattr(os, 'link', None)
        try:
            if original is not None:
                del os.link
            result = self.call("write_file", path="nested/new.txt", content="中文\n")
        finally:
            if original is not None:
                os.link = original
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.root / "nested/new.txt").read_bytes(), "中文\n".encode())
        self.assertEqual(list((self.root / "nested").glob(".miniagent-edit-*")), [])

    def test_create_unsupported_link_falls_back(self):
        for index, error in enumerate([NotImplementedError(), *(
                OSError(code, "unsupported") for code in
                (errno.ENOSYS, errno.ENOTSUP, errno.EPERM, errno.EXDEV))]):
            with self.subTest(error=error), mock.patch.object(os, "link", side_effect=error, create=True):
                result = self.call("write_file", path=f"new{index}.txt", content="new")
            self.assertTrue(result["ok"], result)
            self.assertEqual((self.root / f"new{index}.txt").read_text(), "new")

    def test_create_fallback_preserves_concurrent_file(self):
        def unsupported_link(source, target):
            target.write_text("user content")
            raise OSError(errno.ENOTSUP, "unsupported")
        with mock.patch.object(os, "link", side_effect=unsupported_link, create=True):
            result = self.call("write_file", path="new.txt", content="agent content")
        self.assertEqual(result["error_code"], "FILE_EXISTS")
        self.assertEqual((self.root / "new.txt").read_text(), "user content")
        self.assertEqual(list(self.root.glob(".miniagent-edit-*")), [])

    def test_create_fallback_cleans_up_failed_write(self):
        with mock.patch.object(os, "link", side_effect=NotImplementedError(), create=True), \
                mock.patch.object(os, "fsync", side_effect=[None, OSError("write failed")]):
            result = self.call("write_file", path="new.txt", content="new")
        self.assertEqual(result["error_code"], "IO_ERROR")
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual(list(self.root.glob(".miniagent-edit-*")), [])

    def test_create_link_io_error_does_not_fall_back(self):
        with mock.patch.object(os, "link", side_effect=OSError(errno.EIO, "I/O failure"), create=True):
            result = self.call("write_file", path="new.txt", content="new")
        self.assertEqual(result["error_code"], "IO_ERROR")
        self.assertFalse((self.root / "new.txt").exists())

    def test_edit_file_multiple_blocks_and_order_independence(self):
        first = self.write("one.txt", "a\nb\nc\nd\ne\n")
        result = self.call("edit_file", path="one.txt", edits=[
            {"old_text": "d\ne\n", "new_text": "d\nE\nF\n"},
            {"old_text": "a\nb\n", "new_text": "a\nB\n"},
        ])
        self.assertTrue(result["ok"], result)
        self.assertEqual(first.read_bytes(), b"a\nB\nc\nd\nE\nF\n")
        self.assertEqual(len(self.approvals), 1)

    def test_edit_file_invalid_later_edit_is_atomic_with_diagnostics(self):
        path = self.write("one.txt", "a\nb\nc\n")
        result = self.call("edit_file", path="one.txt", edits=[
            {"old_text": "a\n", "new_text": "A\n"},
            {"old_text": "wrong\n", "new_text": "C\n"},
        ])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertEqual(result["edit_index"], 1)
        self.assertFalse(result["files_modified"])
        self.assertEqual(path.read_bytes(), b"a\nb\nc\n")
        self.assertEqual(self.approvals, [])

    def test_edit_file_preserves_no_final_newline_and_insertions(self):
        path = self.write("one.txt", "end")
        result = self.call("edit_file", path="one.txt", edits=[{"old_text": "end", "new_text": "start\nfinish"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(path.read_bytes(), b"start\nfinish")
        result = self.call("edit_file", path="one.txt", edits=[{"old_text": "start", "new_text": "top\nstart"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(path.read_bytes(), b"top\nstart\nfinish")

    def test_edit_file_rejects_invalid_edits_and_protected_paths(self):
        path = self.write("one.txt", "old\n")
        bad_calls = [
            {"path": "one.txt", "edits": []},
            {"path": "one.txt", "edits": [{"old_text": "", "new_text": "new"}]},
            {"path": "one.txt", "edits": [{"old_text": "old"}]},
            {"path": ".env", "edits": [{"old_text": "old", "new_text": "new"}]},
            {"path": ".git/config", "edits": [{"old_text": "old", "new_text": "new"}]},
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs):
                result = self.call("edit_file", **kwargs)
                self.assertFalse(result["ok"])
                self.assertEqual(path.read_bytes(), b"old\n")

    def test_protected_paths_and_credential_dirs_remain_unavailable(self):
        for name in (".deepseek_api_key", ".openai_api_key", ".api_key", ".env", ".env.local", ".git/config", "provider.key"):
            self.write(name, "SECRET")
            with self.subTest(path=name):
                self.assertEqual(self.call("read_file", path=name)["error_code"], "PATH_DENIED")
                self.assertEqual(self.call("write_file", path=name + "/new", content="x")["error_code"], "PATH_DENIED")
                self.assertEqual(self.call("edit_file", path=name, edits=[{"old_text": "SECRET", "new_text": "x"}])["error_code"], "PATH_DENIED")
        self.assertEqual(self.call("write_file", path="file.txt:stream", content="x")["error_code"], "PATH_DENIED")
        self.assertEqual(self.call("read_file", path="file.txt:stream")["error_code"], "PATH_DENIED")
        with tempfile.TemporaryDirectory() as fake_home:
            home = Path(fake_home).resolve()
            for folder in (".ssh", ".aws", ".gnupg"):
                secret_file = home / folder / "id_test"
                secret_file.parent.mkdir(parents=True, exist_ok=True)
                secret_file.write_text("private-key", encoding="utf-8")
            with mock.patch("pathlib.Path.home", return_value=home):
                for folder in (".ssh", ".aws", ".gnupg"):
                    target = str(home / folder / "id_test")
                    self.assertEqual(self.call("read_file", path=target)["error_code"], "PATH_DENIED")
                    self.assertEqual(self.call("list_directory", path=str(home / folder))["error_code"], "PATH_DENIED")
                    self.assertEqual(self.call("search_text", path=str(home / folder), query="private")["error_code"], "PATH_DENIED")
                    self.assertEqual(self.call("edit_file", path=target, edits=[{"old_text": "private", "new_text": "x"}])["error_code"], "PATH_DENIED")
                    self.assertEqual(self.call("run_command", command="echo hi", cwd=str(home / folder))["error_code"], "PATH_DENIED")

    def test_outside_workspace_read_search_edit_and_cwd_supported(self):
        with tempfile.TemporaryDirectory() as outside:
            ext = Path(outside).resolve()
            nested = ext / "sub" / "note.py"
            nested.parent.mkdir(parents=True)
            nested.write_text("alpha\nneedle_ext\n", encoding="utf-8")
            (ext / ".env").write_text("SECRET_EXT=1\n", encoding="utf-8")

            read = self.call("read_file", path=str(nested))
            self.assertTrue(read["ok"], read)
            self.assertIn("needle_ext", read["content"])

            listing = self.call("list_directory", path=str(ext))
            self.assertTrue(listing["ok"], listing)
            self.assertEqual([item["path"] for item in listing["entries"]], [str(ext / "sub")])

            for disable_rg in (False, True):
                patcher = mock.patch("miniagent.tools.search.detect_rg", return_value=None) if disable_rg else mock.patch("builtins.id", id)
                with patcher:
                    found = self.call("find_files", path=str(ext), pattern="sub/*.py")
                    self.assertTrue(found["ok"], found)
                    self.assertEqual(found["files"], [str(nested)])

                    hits = self.call("search_text", path=str(ext), query="needle_ext", include_glob="sub/**/*.py")
                    self.assertTrue(hits["ok"], hits)
                    self.assertEqual([(row["path"], row["line"]) for row in hits["matches"]], [(str(nested), 2)])

                    env_hits = self.call("search_text", path=str(ext), query="SECRET_EXT")
                    self.assertEqual(env_hits["matches"], [])

            self.approvals.clear()
            edited = self.call("edit_file", path=str(nested), edits=[{"old_text": "needle_ext", "new_text": "updated_ext"}])
            self.assertTrue(edited["ok"], edited)
            self.assertIn("updated_ext", nested.read_text(encoding="utf-8"))
            self.assertTrue(any("Edit outside workspace" in detail for _, detail in self.approvals))

            self.assertEqual(self.call("read_file", path=str(ext / ".env"))["error_code"], "PATH_DENIED")
            self.assertEqual(self.call("run_command", command="echo hi", cwd=str(ext))["called"], "run")

    def test_external_symlink_read_allowed_and_symlink_write_refused(self):
        with tempfile.TemporaryDirectory() as outside:
            foreign = Path(outside) / "foreign.txt"
            foreign.write_text("hello", encoding="utf-8")
            try:
                (self.root / "linked").symlink_to(Path(outside), target_is_directory=True)
                (self.root / "file-link.txt").symlink_to(foreign)
            except OSError:
                self.skipTest("Symlink creation is not available for this user.")
            read = self.call("read_file", path="linked/foreign.txt")
            self.assertTrue(read["ok"], read)
            self.assertIn("hello", read["content"])
            self.assertTrue(self.call("write_file", path="linked/new.txt", content="new")["ok"])
            self.assertEqual((Path(outside) / "new.txt").read_text(), "new")
            self.assertEqual(
                self.call("edit_file", path="file-link.txt", edits=[{"old_text": "hello", "new_text": "x"}])["error_code"],
                "PATH_DENIED",
            )
            self.assertEqual(self.call("write_file", path="file-link.txt", content="x")["error_code"], "PATH_DENIED")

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

    def test_dispatch_rejects_invalid_arguments_and_delegates_commands(self):
        for name, args in [("unknown", {}), ("read_file", []), ("read_file", {}),
                           ("read_file", {"path": "x", "limit": True}),
                           ("find_files", {"limit": 201}), ("find_files", {"typo": 3}),
                           ("run_command", {"command": "echo hello", "timeout": float("nan")}),
                           ("run_command", {"command": "echo hello", "yield_time_ms": -1}),
                           ("run_command", {"command": "echo hello", "timeout": 0}),
                           ("run_command", {"command": "echo hello", "timeout": 10**400}),
                           ("poll_command", {"job_id": "job1", "wait": "invalid"}),
                           ("edit_file", {"path": "x", "edits": [{"old_text": "a", "new_text": "b"}]})]:
            with self.subTest(name=name, args=args):
                self.assertFalse(self.registry.execute(name, args)["ok"])
        self.assertEqual(self.call("run_command", command="echo hello")["called"], "run")
        self.assertEqual(self.call("run_command", command="echo hello", cwd="")["called"], "run")
        self.assertEqual(self.call("run_command", command="echo hello")["timeout"], 600)
        for purpose in ("launch", "service"):
            self.assertEqual(self.call("run_command", command="echo", purpose=purpose)["timeout"], 86400)
            self.assertEqual(self.call("run_command", command="echo", purpose=purpose, timeout=2)["timeout"], 2)
        self.assertEqual(self.call("run_command", command="echo", yield_time_ms=90000)["yield_time_ms"], 60000)
        schema = next(s['function'] for s in self.registry.schemas if s['function']['name'] == 'run_command')
        run_props = schema['parameters']['properties']
        self.assertIn('background', run_props)
        self.assertNotIn('yield_time_ms', run_props)
        self.assertTrue(self.call('run_command', command='echo hello', background=True)['background'])
        self.assertEqual(self.call("run_command", command="echo hello", timeout=120)["timeout"], 120)
        self.assertEqual(self.call("run_command", command="echo hello", yield_time_ms=60000)["yield_time_ms"], 60000)
        poll = next(s['function'] for s in self.registry.schemas if s['function']['name'] == 'poll_command')
        props = poll['parameters']['properties']
        self.assertNotIn('wait_ms', props)
        self.assertNotIn('wait_for_completion', props)
        for mode in ['completion', 'output', 'immediate']:
            self.assertIn(mode, props['wait']['enum'])
            self.assertEqual(self.call("poll_command", job_id="job1", wait=mode)["wait"], mode)
        for wait_ms in [0, 60001, 300000, 900000]:
            self.assertEqual(self.call("poll_command", job_id="job1", wait_ms=wait_ms)["wait_ms"], wait_ms)
        self.assertEqual(self.call("poll_command", job_id="job1", offset=20)["offset"], 20)
        self.assertEqual(self.call("cancel_command", job_id="job1")["called"], "cancel")
        self.assertEqual(self.call("run_command", command="echo hello", cwd="../")["called"], "run")
        self.assertEqual(self.call("run_command", command="echo hello", cwd=".git")["error_code"], "PATH_DENIED")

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

    def test_error_codes_distinguish_conflicts_denials_and_io_errors(self):
        self.write("a.txt", b"old\n")
        conflict = self.call("edit_file", path="a.txt", edits=[{"old_text": "missing", "new_text": "new"}])
        self.assertEqual(conflict["error_code"], "EDIT_CONFLICT")
        self.registry.approve = lambda *args: False
        denied = self.call("edit_file", path="a.txt", edits=[{"old_text": "old", "new_text": "new"}])
        self.assertEqual(denied["error_code"], "APPROVAL_DENIED")
        self.assertFalse(denied["retryable"])
        self.registry.approve = self.approve
        with mock.patch("miniagent.tools.files.os.replace", side_effect=OSError("SECRET simulated failure")):
            failed = self.call("edit_file", path="a.txt", edits=[{"old_text": "old", "new_text": "new"}])
        self.assertEqual(failed["error_code"], "IO_ERROR")
        self.assertEqual(self.registry.changes.records[-1].status, "unconfirmed")
        self.assertNotIn("SECRET", json.dumps(failed))
        self.assertEqual((self.root / "a.txt").read_bytes(), b"old\n")

    def test_file_approval_error_and_cancel_never_write(self):
        self.registry.approve = mock.Mock(side_effect=RuntimeError("SECRET approval failed"))
        result = self.call("write_file", path="new.txt", content="new")
        self.assertEqual(result["error_code"], "APPROVAL_FAILED")
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertFalse((self.root / "new.txt").exists())
        event = threading.Event()
        self.registry.process_manager.cancel_event = event
        self.registry.approve = lambda *args: event.set() or True
        with self.assertRaises(KeyboardInterrupt):
            self.call("write_file", path="new.txt", content="new")
        self.assertFalse((self.root / "new.txt").exists())


if __name__ == "__main__":
    unittest.main()
