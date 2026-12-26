"""Regression coverage for edit_file diagnostics, recovery hints and legacy display."""
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock

from miniagent.budget import model_observation, parse_observation, preview_result
from miniagent.edit_recovery import EditRecovery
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

    def edit(self, *pairs):
        edits = [{"old_text": old, "new_text": new} for old, new in pairs]
        return self.tools.execute("edit_file", {"path": "ui.py", "edits": edits})

    def test_empty_file_guides_to_write_file_and_symlink_is_refused(self):
        self.target.touch()
        result = self.edit(("missing", "ok"))
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertIn("write_file", result["error"])
        self.assertFalse(result["files_modified"])
        self.assertTrue(self.tools.execute("write_file", {"path": "ui.py", "content": "ok\n"})["ok"])
        self.assertEqual(self.target.read_bytes(), b"ok\n")
        saved = self.root / "saved.txt"
        saved.write_bytes(b"keep")
        link = self.root / "link.txt"
        try:
            link.symlink_to(saved)
        except OSError:
            self.skipTest("symlinks unavailable")
        refused = self.tools.execute("write_file", {"path": "link.txt", "content": "overwrite"})
        self.assertEqual(refused["error_code"], "PATH_DENIED")
        self.assertEqual(saved.read_bytes(), b"keep")

    def test_multiple_mismatches_report_near_lines_and_write_nothing(self):
        original = ("from .transcript import TextRecord, Transcript, search_records\n" + "\n" * 550
                    + "unchanged\n    def usage(self, usage, *, compact=False):\n")
        self.target.write_bytes(original.encode())
        result = self.edit(
            ("from .transcript import SummaryRecord, TextRecord, Transcript, search_records", "updated import"),
            ("unchanged", "middle"),
            ("    def usage(self, usage, *, compact=False, round_number=None):", "updated method"),
        )
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertEqual(result["failed_count"], 2)
        self.assertEqual([(e["edit_index"], e["near_line"]) for e in result["failed_edits"]], [(0, 1), (2, 553)])
        self.assertIn("compact=False):", result["failed_edits"][1]["actual"])
        self.assertFalse(result["files_modified"])
        self.approve.assert_not_called()
        self.assertEqual(self.target.read_bytes(), original.encode())
        fixed = self.edit(
            ("from .transcript import TextRecord, Transcript, search_records", "updated import"),
            ("unchanged", "middle"),
            ("    def usage(self, usage, *, compact=False):", "updated method"),
        )
        self.assertTrue(fixed["ok"], fixed)
        self.assertEqual(fixed["edits_applied"], 3)
        self.approve.assert_called_once()
        self.assertTrue(self.target.read_bytes().endswith(b"middle\nupdated method\n"))

    def test_trailing_whitespace_relaxes_but_indentation_and_punctuation_stay_strict(self):
        original = "first  \n    value = ‘test-secret’\nlast\t\n".encode()
        self.target.write_bytes(original)
        for text in ("first\nvalue = ‘test-secret’\nlast", "first\n    value = 'test-secret'\nlast"):
            result = self.edit((text, "first\nnew\nlast"))
            self.assertFalse(result["ok"])
            self.assertNotIn("test-secret", str(result))
            self.assertEqual(self.target.read_bytes(), original)
        ok = self.edit(("first\n    value = ‘test-secret’\nlast", "first  \nnew\nlast\t"))
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(self.target.read_bytes(), b"first  \nnew\nlast\t\n")

    def test_diagnostic_limits_and_secret_redaction_before_clipping(self):
        self.target.write_bytes(("x" * 155 + "test-secret\n").encode())
        result = self.edit(*[("x" * 155 + "wrong", "new") for _ in range(8)])
        self.assertEqual(result["failed_count"], 8)
        self.assertEqual(len(result["failed_edits"]), 5)
        self.assertNotIn("test-", result["actual"])
        self.assertNotIn("test-secret", json.dumps(result))
        self.approve.assert_not_called()

    def test_read_only_and_approval_time_edit_wins(self):
        self.target.write_bytes(b"old\n")
        self.tools.permission_mode = lambda: "read-only"
        self.assertEqual(self.edit(("old", "new"))["error_code"], "PERMISSION_DENIED")
        self.approve.assert_not_called()
        self.tools.permission_mode = lambda: "ask"
        self.approve.side_effect = lambda *_: self.target.write_bytes(b"user edit\n")
        self.assertEqual(self.edit(("old", "new"))["error_code"], "EDIT_CONFLICT")
        self.assertEqual(self.target.read_bytes(), b"user edit\n")

    def test_stream_and_failure_display(self):
        terminal = Terminal(Redactor("test-secret"), plain=True)
        terminal.editor = object()
        args = {"path": "ui.py", "edits": [{"old_text": "old", "new_text": "test-secret"}]}
        stream = json.dumps(args)
        for end in range(1, len(stream)):
            terminal.tool_stream(dict(index=0, id="id", name="edit_file", arguments=stream[:end]))
        record = terminal.events[0]
        shown = "".join(t for _, t in tool_fragments(record))
        self.assertIn("ui.py", shown)
        self.assertIn("生成中", shown)
        self.assertNotIn("test-secret", shown)
        terminal.tool("edit_file", args, call_id="id")
        self.assertIs(record, terminal.current_tool)
        self.target.write_bytes(b"old_value\n")
        record.result = self.edit(("old_val", "new"), ("missing", "x"))
        shown = "".join(t for _, t in tool_fragments(record, detailed=True))
        self.assertIn("未写入", shown)
        self.assertIn("预期原文", shown)
        self.assertIn("edits[1]", shown)

    def test_recovery_preview_and_streak(self):
        self.target.write_bytes(b"old\n")
        state = EditRecovery()
        for _ in range(2):
            result = self.edit(("wrong1", "new1"), ("wrong2", "new2"))
            state.observe("edit_file", result)
        self.assertTrue(result["recovery"]["repeated_error"])
        self.assertIn("no files", result["recovery"]["hint"])
        result["failed_edits"][0]["actual"] = "a" * 4000
        message = dict(role="tool", tool_call_id="id", content=json.dumps(result))
        preview = json.loads(preview_result(message, 1000)["content"])
        self.assertTrue(preview["diagnostics_truncated"])
        self.assertEqual(preview["result_ref"], "id")
        self.assertIn("read_tool_result", preview["guidance"])
        self.assertEqual(preview["recovery"], result["recovery"])
        state.observe("write_file", {"ok": True})
        self.assertEqual(state.failures, 0)

    def test_edit_conflict_includes_context_window_and_projects_plain_text(self):
        lines = [f"line_{i:02d} = '{i}'" for i in range(1, 41)]
        lines[24] = "target_value = 'actual'  # test-secret"
        self.target.write_bytes(("\n".join(lines) + "\n").encode())
        result = self.edit(("target_value = 'wrong'", "target_value = 'new'"))
        self.assertEqual(result["error_code"], "EDIT_CONFLICT")
        self.assertEqual(result["near_line"], 25)
        self.assertIn("15: line_15 = '15'", result["context"])
        self.assertIn("25: target_value = 'actual'  # [REDACTED]", result["context"])
        self.assertIn("35: line_35 = '35'", result["context"])
        self.assertNotIn("test-secret", json.dumps(result))
        self.assertIn("context snippet", result["next_action"])
        projected = model_observation({"role": "tool", "tool_call_id": "e1", "content": json.dumps(result)}, "edit_file")
        meta, body = parse_observation(projected["content"])
        self.assertNotIn("context", meta)
        self.assertIn("25: target_value = 'actual'  # [REDACTED]", body)

        dup = ["alpha", "dup_line", "beta", *[f"pad_{i}" for i in range(15)], "gamma", "dup_line", "delta"]
        self.target.write_bytes(("\n".join(dup) + "\n").encode())
        ambiguous = self.edit(("dup_line", "fixed"))
        self.assertEqual(ambiguous["candidate_lines"], [2, 20])
        self.assertIn("1: alpha\n2: dup_line\n3: beta\n...\n19: gamma\n20: dup_line\n21: delta", ambiguous["context"])
