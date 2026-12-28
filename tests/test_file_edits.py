"""Behavioral checks for bounded reads and changes that preserve existing work."""
import json
import errno
import os
from pathlib import Path
import stat
import tempfile
import threading
from unittest import mock

from tests.file_tool_case import FileToolCase


class FileEditTests(FileToolCase):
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
