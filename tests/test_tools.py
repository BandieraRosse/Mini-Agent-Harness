"""Behavioral checks for bounded reads and changes that preserve existing work."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.file_tool_case import FileToolCase


class ToolTests(FileToolCase):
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


if __name__ == "__main__":
    unittest.main()
