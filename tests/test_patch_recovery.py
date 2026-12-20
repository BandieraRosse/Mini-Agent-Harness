"""Regression coverage for patch parsing, diagnostics and session-local repair."""
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

from miniagent.presentation import tool_fragments
from miniagent.security import Redactor
from miniagent.tools import ToolRegistry
from miniagent.ui import Terminal
from tests.storage_case import StorageCase


class PatchRecovery(StorageCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.target = self.root / "ui.py"
        self.approve = Mock(return_value=True)
        self.tools = ToolRegistry(self.root, None, self.approve, Redactor("test-secret"))

    def edit(self, body, **kwargs):
        text = "\n*** Begin Patch\n*** Update File: ui.py\n" + body + "\n*** End Patch\n\n"
        return self.tools.execute("apply_patch", dict(patch=text, **kwargs))

    def test_two_real_mismatches_and_partial_retry(self):
        original = ("from .transcript import TextRecord, Transcript, search_records\n" + "\n" * 550
                    + "unchanged\n    def usage(self, usage, *, compact=False):\n")
        self.target.write_bytes(original.encode())
        other = self.root / "core.py"
        other.write_bytes(b"first\n")
        bad = ("@@\n-from .transcript import SummaryRecord, TableRecord, TextRecord, Transcript, search_records\n"
               "+updated import\n@@\n-unchanged\n+middle\n@@\n"
               "-    def usage(self, usage, *, compact=False, round_number=None):\n+updated method\n"
               "*** Update File: core.py\n@@\n-first\n+second")
        result = self.edit(bad)
        self.assertEqual(result["total_hunks"], 4)
        self.assertEqual([(e["hunk"], e["near_line"]) for e in result["failed_hunks"]], [(1, 1), (3, 553)])
        self.assertIn("compact=False):", result["failed_hunks"][1]["actual"])
        self.assertFalse(result["files_modified"])
        self.approve.assert_not_called()
        self.assertEqual(other.read_bytes(), b"first\n")
        token = result["patch_id"]
        correction = ("@@\n-from .transcript import TextRecord, Transcript, search_records\n+updated import\n"
                      "@@\n-    def usage(self, usage, *, compact=False):\n+updated method")
        self.assertFalse(self.edit("@@\n-first\n+bad", patch_id=token)["ok"])
        self.assertTrue(self.edit(correction, patch_id=token)["ok"])
        self.approve.assert_called_once()
        self.assertIn("core.py", self.approve.call_args.args[1])
        self.assertEqual(other.read_bytes(), b"second\n")
        self.assertTrue(self.target.read_bytes().endswith(b"middle\nupdated method\n"))
        self.assertEqual(self.edit(correction, patch_id=token)["error_code"], "EDIT_CONFLICT")

    def test_bare_blank_is_context_only(self):
        self.target.write_bytes(b"notice()\r\n\r\ndef _run():\r\n")
        self.assertTrue(self.edit("@@\n notice()\n\n-def _run():\n+def run():")["ok"])
        self.assertEqual(self.target.read_bytes(), b"notice()\r\n\r\ndef run():\r\n")
        self.target.write_bytes(b"notice()\ndef _run():\n")
        self.assertFalse(self.edit("@@\n notice()\n\n-def _run():\n+def run():")["ok"])

    def test_syntax_and_truncation(self):
        bad = self.edit("@@\n-a\n+b\n@@\nmissing prefix")
        self.assertEqual(bad["error_code"], "PATCH_SYNTAX_ERROR")
        self.assertEqual((bad["path"], bad["patch_line"], bad["hunk"]), ("ui.py", 8, 2))
        self.assertIn("missing prefix", bad["offending_line"])
        truncated = self.tools.execute("apply_patch", {"patch": "*** Begin Patch\n*** Update File: ui.py"})
        self.assertIn("truncation", truncated["error"])
        self.approve.assert_not_called()

    def test_anchor_and_eof_disambiguate(self):
        self.target.write_bytes(b"one\nsame\ntwo\nsame\n")
        result = self.edit("@@\n-same\n+new")
        self.assertEqual(result["failed_hunks"][0]["candidate_lines"], [2, 4])
        for header, suffix in (("@@ two", ""), ("@@", "\n*** End of File")):
            self.target.write_bytes(b"one\nsame\ntwo\nsame\n")
            self.assertTrue(self.edit(header + "\n-same\n+new" + suffix)["ok"])
            self.assertEqual(self.target.read_bytes(), b"one\nsame\ntwo\nnew\n")
        self.assertFalse(self.edit("@@ absent\n-new\n+oops")["ok"])
        self.assertFalse(self.edit("@@\n-same\n+oops\n*** End of File")["ok"])

    def test_only_context_trailing_whitespace_relaxes(self):
        original = "first  \n    value = ‘test-secret’\nlast\t\n".encode()
        self.target.write_bytes(original)
        for text in ("value = ‘test-secret’", "    value = 'test-secret'", "    value = ‘test-secret’ "):
            result = self.edit("@@\n first\n-" + text + "\n+new\n last")
            self.assertFalse(result["ok"])
            self.assertNotIn("test-secret", str(result))
            self.assertEqual(self.target.read_bytes(), original)
        self.assertTrue(self.edit("@@\n first\n-    value = ‘test-secret’\n+new\n last")["ok"])
        self.assertEqual(self.target.read_bytes(), b"first  \nnew\nlast\t\n")

    def test_repair_stale_expired_denied_or_changed_session(self):
        self.target.write_bytes(b"old\n")
        other = self.root / "core.py"
        other.write_bytes(b"a\n")
        body = "@@\n-wrong\n+new\n*** Update File: core.py\n@@\n-a\n+b"
        fix = "@@\n-old\n+new"
        token = self.edit(body)["patch_id"]
        other.write_bytes(b"user edit\n")
        self.assertEqual(self.edit(fix, patch_id=token)["error_code"], "EDIT_CONFLICT")
        other.write_bytes(b"a\n")
        token = self.edit(body)["patch_id"]
        with patch("miniagent.tools.patch_retry.time.monotonic", return_value=float("inf")):
            self.assertEqual(self.edit(fix, patch_id=token)["error_code"], "EDIT_CONFLICT")
        self.tools.bind_session(object())
        self.assertEqual(self.edit(fix, patch_id=token)["error_code"], "EDIT_CONFLICT")
        self.approve.assert_not_called()
        self.approve.return_value = False
        token = self.edit(body)["patch_id"]
        self.assertTrue(self.edit(fix, patch_id=token)["declined"])
        self.assertEqual(other.read_bytes(), b"a\n")
        self.assertEqual(self.target.read_bytes(), b"old\n")

    def test_limits_and_order(self):
        self.target.write_bytes(b"one\ntwo\n")
        result = self.edit("@@\n-two\n+2\n@@\n-one\n+1")
        self.assertEqual(result["failed_hunks"][0]["reason"], "overlap_or_out_of_order")
        result = self.edit("\n".join("@@\n-wrong\n+new" for _ in range(8)))
        self.assertEqual(result["failed_count"], 8)
        self.assertEqual(len(result["failed_hunks"]), 5)
        self.assertNotIn("patch_id", result)
        self.approve.assert_not_called()

    def test_long_hunk_reports_late_difference_and_redacts_before_clipping(self):
        lines = [f"line {i}" for i in range(20)]
        self.target.write_bytes(("\n".join(lines) + "\n" + "x" * 194 + "test-secret\n").encode())
        body = "@@\n" + "".join(f" {line}\n" for line in lines) + "-wrong\n+new"
        detail = self.edit(body)["failed_hunks"][0]
        self.assertEqual(detail["near_line"], 21)
        self.assertEqual(detail["expected"], "wrong")
        self.assertNotIn("test-", detail["actual"])

    def test_read_only_cannot_repair_and_approval_time_edit_wins(self):
        self.target.write_bytes(b"old\n")
        token = self.edit("@@\n-wrong\n+new")["patch_id"]
        self.tools.permission_mode = lambda: "read-only"
        fix = "@@\n-old\n+new"
        self.assertEqual(self.edit(fix, patch_id=token)["error_code"], "PERMISSION_DENIED")
        self.approve.assert_not_called()
        self.tools.permission_mode = lambda: "ask"
        self.approve.side_effect = lambda *_: self.target.write_bytes(b"user edit\n")
        self.assertEqual(self.edit(fix, patch_id=token)["error_code"], "EDIT_CONFLICT")
        self.assertEqual(self.target.read_bytes(), b"user edit\n")

    def test_stream_and_failure(self):
        terminal = Terminal(Redactor("test-secret"), plain=True)
        terminal.editor = object()
        args = {"patch": "*** Begin Patch\n*** Update File: ui.py\n@@\n-old\n+test-secret\n*** End Patch"}
        stream = json.dumps(args)
        for end in range(1, len(stream)):
            terminal.tool_stream(dict(index=0, id="id", name="apply_patch", arguments=stream[:end]))
        record = terminal.events[0]
        shown = "".join(t for _, t in tool_fragments(record))
        self.assertIn("ui.py", shown)
        self.assertIn("+1 −1", shown)
        self.assertIn("生成中", shown)
        self.assertNotIn("test-secret", shown)
        terminal.tool("apply_patch", args, call_id="id")
        self.assertIs(record, terminal.current_tool)
        self.target.write_bytes(b"other\n")
        record.result = self.edit("@@\n-old\n+new")
        shown = "".join(t for _, t in tool_fragments(record, detailed=True))
        self.assertIn("未写入", shown)
        self.assertIn("预期原文", shown)
