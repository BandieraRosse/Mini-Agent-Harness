import json
import unittest

from miniagent.budget import model_observation, parse_observation, preview_result

from tests.test_core import call


class ObservationProjectionTests(unittest.TestCase):
    def test_text_observations_avoid_json_escaping_and_keep_preview_metadata(self):
        code = '1: pattern = r"foo\\bar"\n2: msg = "hello \\"world\\""\n'
        read_raw = {"ok": True, "path": "demo.py", "offset": 1, "total_lines": 2, "content": code}
        read_proj = model_observation({"role": "tool", "tool_call_id": "r1", "content": json.dumps(read_raw)}, "read_file")["content"]
        meta, body = parse_observation(read_proj)
        self.assertEqual(meta, {"ok": True, "path": "demo.py", "total_lines": 2})
        self.assertEqual(body, code)
        self.assertLess(len(read_proj), len(json.dumps(read_raw, ensure_ascii=False, separators=(",", ":"))))
        # Empty read_file stays compact single-line JSON.
        empty_raw = {"ok": True, "path": "empty.py", "offset": 1, "total_lines": 0, "content": ""}
        empty_proj = model_observation({"role": "tool", "tool_call_id": "r2", "content": json.dumps(empty_raw)}, "read_file")["content"]
        self.assertEqual(json.loads(empty_proj), {"ok": True, "path": "empty.py", "total_lines": 0, "content": ""})
        # preview_result preserves operational metadata from plain-text command observations.
        cmd_raw = {"ok": False, "complete": True, "exit_code": 2, "error_code": "COMMAND_FAILED",
                   "job_id": "j1", "has_more": True, "next_offset": 100, "output": "line\n" * 600}
        cmd_msg = model_observation({"role": "tool", "tool_call_id": "c1", "content": json.dumps(cmd_raw)}, "run_command")
        preview = json.loads(preview_result(cmd_msg, 300)["content"])
        self.assertEqual(preview["exit_code"], 2)
        self.assertEqual(preview["job_id"], "j1")
        self.assertTrue(preview["context_truncated"])
        self.assertEqual(preview["result_ref"], "c1")

    def test_discovery_observations_use_plain_text_and_keep_empty_json(self):
        listing = {"ok": True, "entries": [{"path": "miniagent", "type": "directory"}, {"path": "README.md", "type": "file"}], "truncated": False}
        meta, body = parse_observation(model_observation({"role": "tool", "tool_call_id": "d1", "content": json.dumps(listing)}, "list_directory")["content"])
        self.assertEqual(meta, {"ok": True})
        self.assertEqual(body, "miniagent/\nREADME.md")

        syms = {"ok": True, "path": "a.py", "symbols": [["Foo", "class", 1, 10], ["Foo.bar", "function", 2, 5]], "truncated": False}
        meta, body = parse_observation(model_observation({"role": "tool", "tool_call_id": "s1", "content": json.dumps(syms)}, "list_symbols")["content"])
        self.assertEqual(meta, {"ok": True, "path": "a.py"})
        self.assertEqual(body, "class Foo 1-10\nfunction Foo.bar 2-5")

        files_only = {"ok": True, "files": ["a.py", "b.py"], "truncated": True, "next_offset": 2}
        meta, body = parse_observation(model_observation({"role": "tool", "tool_call_id": "q1", "content": json.dumps(files_only)}, "search_text")["content"])
        self.assertEqual(meta, {"ok": True, "truncated": True, "next_offset": 2})
        self.assertEqual(body, "a.py\nb.py")

        empty = {"ok": True, "entries": [], "truncated": False}
        self.assertEqual(json.loads(model_observation({"role": "tool", "tool_call_id": "e1", "content": json.dumps(empty)}, "list_directory")["content"]),
                         {"ok": True, "entries": []})

    def test_read_file_dedup_is_cache_safe_and_recovers_when_truncated(self):
        from miniagent.budget import model_history
        body = "\n".join(f"{i}: line content number {i:03d}" for i in range(1, 25))
        raw = json.dumps({"ok": True, "path": "demo.py", "offset": 1, "total_lines": 24, "content": body})
        changed = json.dumps({"ok": True, "path": "demo.py", "offset": 1, "total_lines": 24, "content": body + "\n25: edited"})
        history = [
            {"role": "assistant", "content": None, "tool_calls": [call("r1", '{"path":"demo.py"}', "read_file")]},
            {"role": "tool", "tool_call_id": "r1", "content": raw},
            {"role": "assistant", "content": None, "tool_calls": [call("r2", '{"path":"demo.py"}', "read_file")]},
            {"role": "tool", "tool_call_id": "r2", "content": raw},
            {"role": "assistant", "content": None, "tool_calls": [call("r3", '{"path":"demo.py"}', "read_file")]},
            {"role": "tool", "tool_call_id": "r3", "content": changed},
        ]
        projected = list(model_history(history))
        _, first_body = parse_observation(projected[1]["content"])
        self.assertEqual(first_body, body)
        second = json.loads(projected[3]["content"])
        self.assertEqual(second["unchanged_since"], "r1")
        self.assertEqual(second["lines"], [1, 24])
        _, third_body = parse_observation(projected[5]["content"])
        self.assertIn("25: edited", third_body)
        # If the earlier read was truncated by preview_count, the later identical read stays full.
        previewed = list(model_history(history, preview_count=2, limit=250))
        self.assertIn("result_ref", json.loads(previewed[1]["content"]))
        self.assertNotIn("unchanged_since", previewed[3]["content"])

    def test_model_history_preserves_focused_rereads_and_metadata(self):
        from miniagent.budget import model_history, model_observation
        full_lines = [f"{i}: line content number {i:03d}" for i in range(1, 41)]
        subset_body = "\n".join(full_lines[9:25])
        edited_subset = "\n".join([*full_lines[9:15], "16: edited line content 016", *full_lines[16:25]])
        full_raw = json.dumps({"ok": True, "path": "demo.py", "offset": 1, "total_lines": 40,
                               "content": "\n".join(full_lines)})
        subset_raw = json.dumps({"ok": True, "path": "demo.py", "offset": 10, "total_lines": 40,
                                 "next_offset": 26, "truncated": True, "content": subset_body})
        edited_raw = json.dumps({"ok": True, "path": "demo.py", "offset": 10, "total_lines": 40,
                                 "content": edited_subset})
        history = [
            {"role": "assistant", "content": None, "tool_calls": [call("r1", '{"path":"demo.py"}', "read_file")]},
            {"role": "tool", "tool_call_id": "r1", "content": full_raw},
            {"role": "assistant", "content": None, "tool_calls": [call("r2", '{"path":"demo.py","offset":10,"limit":16}', "read_file")]},
            {"role": "tool", "tool_call_id": "r2", "content": subset_raw},
            {"role": "assistant", "content": None, "tool_calls": [call("r3", '{"path":"demo.py","offset":10,"limit":16}', "read_file")]},
            {"role": "tool", "tool_call_id": "r3", "content": edited_raw},
        ]
        projected = list(model_history(history))
        sub, focused = parse_observation(projected[3]["content"])
        self.assertEqual(focused, subset_body)
        _, edited_body = parse_observation(projected[5]["content"])
        self.assertIn("16: edited line content 016", edited_body)

        # Verify remaining_headings and top_files survive model_observation projection.
        md_obs = model_observation({"role": "tool", "tool_call_id": "m1", "content": json.dumps({
            "ok": True, "path": "docs/distribution.md", "offset": 1, "total_lines": 249,
            "next_offset": 120, "truncated": True, "content": "1: # Title",
            "remaining_headings": ["162: ## 4. 发布更新"],
        })}, "read_file")
        md_meta, _ = parse_observation(md_obs["content"])
        self.assertEqual(md_meta["remaining_headings"], ["162: ## 4. 发布更新"])

        search_obs = model_observation({"role": "tool", "tool_call_id": "s1", "content": json.dumps({
            "ok": True, "matches": [{"path": "a.py", "line": 1, "text": "hit"}],
            "next_offset": 1, "truncated": True, "top_files": {"a.py": 10},
        })}, "search_text")
        search_meta, _ = parse_observation(search_obs["content"])
        self.assertEqual(search_meta["top_files"], {"a.py": 10})

    def test_command_projection_strips_ansi_and_collapses_progress_and_blanks(self):
        raw_out = "\x1b[31mFAIL\x1b[0m \x1b]8;;https://example.com\x07link\x1b]8;;\x07\n10%\r50%\r100%\r\n\r\n\r\n\r\ndone\n"
        cmd_raw = {"ok": False, "complete": True, "exit_code": 1, "error_code": "COMMAND_FAILED", "output": raw_out}
        projected = model_observation({"role": "tool", "tool_call_id": "c2", "content": json.dumps(cmd_raw)}, "run_command")
        meta, body = parse_observation(projected["content"])
        self.assertEqual(meta, {"ok": False, "complete": True, "exit_code": 1, "error_code": "COMMAND_FAILED"})
        self.assertEqual(body, "FAIL link\n100%\n\ndone\n")
        ansi_only = {"ok": True, "complete": True, "exit_code": 0, "output": "\x1b[32m\x1b[0m"}
        empty_proj = model_observation({"role": "tool", "tool_call_id": "c3", "content": json.dumps(ansi_only)}, "run_command")
        self.assertEqual(json.loads(empty_proj["content"]), {"ok": True, "complete": True, "exit_code": 0})
