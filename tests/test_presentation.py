import json
import unittest

from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.security import Redactor
from miniagent.ui import Terminal


def rendered(record, detailed=False):
    return "".join(text for _, text in tool_fragments(record, detailed))


class PresentationTests(unittest.TestCase):
    def test_goal_evidence_is_visible_and_detailed_view_preserves_arguments(self):
        evidence = "验证结果" * 50
        record = ToolRecord("update_goal", {"status": "complete", "evidence": evidence},
                            {"ok": True, "status": "complete"})
        text = rendered(record)
        self.assertIn("提交验收", text)
        self.assertIn("验证结果", text)
        self.assertNotIn(evidence, text)
        self.assertIn(evidence, rendered(record, True))

    def test_plan_summary_and_full_steps(self):
        step = "检查" * 70
        args = dict(plan=[dict(step=step, status="pending")], explanation="新增验证")
        record = ToolRecord("update_plan", args, dict(ok=True, total=1, completed=0))
        self.assertIn("待办", rendered(record))
        self.assertIn("新增验证", rendered(record))
        self.assertNotIn(step, rendered(record))
        self.assertIn(step, rendered(record, detailed=True))
        record.result = dict(ok=False, error="Invalid plan")
        self.assertNotIn("待办", rendered(record))
        self.assertIn("Invalid plan", rendered(record))

    def test_real_command_failure_keeps_diagnostics_and_hides_generic_advice(self):
        from miniagent.tool_errors import tool_failure
        for position in (0, 5, 10):
            lines = [f"step {i}" for i in range(10)]
            lines[position:position] = ['FAIL: test_one', '  File "test.py", line 9', 'AssertionError: bad']
            result = tool_failure("COMMAND_FAILED", "Command exited with code 1.",
                                  exit_code=1, output="\n".join(lines))
            record = ToolRecord("run_command", {"command": "test"}, result)
            text = rendered(record)
            self.assertLess(text.index("FAIL:"), text.index("test.py"))
            self.assertLess(text.index("test.py"), text.index("AssertionError"))
            self.assertNotIn("Command exited", text)
            self.assertNotIn("Inspect the exit", text)
            self.assertIn("Command exited", rendered(record, True))
            result["output"] = ""
            self.assertIn("无输出", rendered(record))

    def test_fallback_and_width_preserve_both_ends(self):
        record = ToolRecord("run_command", {"command": "python " + "中" * 200 + ".py"},
                            {"exit_code": 1, "output": "first\n2\n3\n4\n5\nlast"})
        text = rendered(record)
        self.assertIn("first", text)
        self.assertIn("last", text)
        record.result["output"] = "Error: " + "中" * 150 + "/test.py"
        for width in (40, 80, 120):
            text = "".join(t for _, t in tool_fragments(record, width=width))
            self.assertIn("python", text)
            self.assertIn(".py · 失败 · exit 1", text)
            self.assertIn("Error:", text)
            self.assertIn("/test.py", text)
            self.assertIn("长行已折叠", text)

    def test_streaming_call_shows_progress_and_readable_command(self):
        record = ToolRecord("run_command", {}, streaming=True)
        self.assertIn("生成中", rendered(record))
        record.args = {"command": "python test.py", "internal": "hidden"}
        for detailed in (False, True):
            text = rendered(record, detailed)
            self.assertIn("Run · 生成中\n  │ python test.py", text)
            self.assertNotIn("hidden", text)

    def test_poll_distinguishes_log_views_and_immediate_checks(self):
        for options, label in [({"offset": 0}, "查看任务输出"), ({"output_mode": "tail"}, "查看任务输出"),
                               ({"wait_ms": 0}, "检查已有任务"), ({}, "等待已有任务")]:
            record = ToolRecord("poll_command", {"job_id": "abc", **options}, poll_source={"command": "make"})
            self.assertIn(label + " make", rendered(record))

    def test_command_summary_shows_runtime_limit_and_remaining_while_running(self):
        result = {"ok": True, "status": "running", "timeout": 600, "remaining": 580.5}
        text = rendered(ToolRecord("poll_command", {"job_id": "job1"}, result))
        self.assertIn("总时限 600s", text)
        self.assertIn("剩余 580.5s", text)
        result.update(status="completed", remaining=0)
        self.assertNotIn("剩余", rendered(ToolRecord("poll_command", {"job_id": "job1"}, result)))

    def test_read_summary_names_range_and_previews_tail(self):
        record = ToolRecord("read_file", {"path": "中文.py"}, {
            "ok": True, "path": "中文.py", "offset": 5, "total_lines": 20,
            "content": "5: private detail\n6: second",
            "truncated": True,
        })
        text = rendered(record)
        self.assertIn("中文.py", text)
        self.assertIn("5–6 / 20", text)
        self.assertIn("本次仅读取部分文件", text)
        self.assertNotIn("截断", text)
        self.assertIn("private detail", text)

    def test_search_summaries_count_returned_results(self):
        for name, args, field in [("search_text", {"query": "你好English"}, "matches"),
                                  ("find_files", {"pattern": "*.py"}, "files"),
                                  ("list_directory", {"path": "src"}, "entries")]:
            with self.subTest(name=name):
                text = rendered(ToolRecord(name, args, {"ok": True, field: ["one", "two"]}))
                self.assertIn("2 ", text)
                self.assertIn("returned", text)
                self.assertIn(next(iter(args.values())), text)

    def test_regex_and_literal_search_titles(self):
        for regex, label in [(True, "Regex"), (False, "Search")]:
            record = ToolRecord("search_text", {"query": "^def", "regex": regex}, {"ok": True, "matches": []})
            self.assertIn(label + " ^def", rendered(record))

    def test_success_output_preview_has_tail_and_disclosure(self):
        record = ToolRecord("run_command", {"command": "python -m unittest", "cwd": "tests"}, {
            "ok": True, "exit_code": 0, "elapsed": 1.23, "output": "one\ntwo\nthree\nfour\nfive"})
        record.result_tokens = 42
        text = rendered(record)
        self.assertIn("python -m unittest", text)
        self.assertNotIn("工作目录", text)
        self.assertIn("工作目录: tests", rendered(record, True))
        self.assertIn("exit 0", text)
        self.assertIn("1.23s", text)
        self.assertNotIn("one\n", text)
        self.assertIn("three", text)
        self.assertTrue(text.splitlines()[0].endswith("1.23s · 结果 ≈42 tokens · tests · 2 行已折叠"))
        self.assertEqual(text.count("已折叠"), 1)
        self.assertIn("启动时加 --verbose", "".join(t for _, t in tool_fragments(record, interactive=False)))

    def test_failed_output_shows_tail_error_exit_and_disclosure(self):
        output = "\n".join(f"failure-{index}" for index in range(8))
        record = ToolRecord("run_command", {"command": "python test.py"}, {
            "ok": False, "exit_code": 2, "output": output, "error": "could not capture"})
        text = rendered(record)
        for line in output.splitlines()[-4:]:
            self.assertIn(line, text)
        self.assertNotIn("failure-0", text)
        self.assertIn("4 行已折叠", text)
        self.assertIn("行已折叠", text.splitlines()[0])
        for line in output.splitlines():
            self.assertIn(line, rendered(record, True))
        self.assertIn("could not capture", text)
        self.assertIn("exit 2", text)
        self.assertTrue(any(style == "class:tool.error" for style, _ in tool_fragments(record)))

    def test_edit_summary_counts_diff_and_names_files(self):
        diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n-old\n+new\n+extra\n"
        record = ToolRecord("apply_patch", {"patch": diff}, {
            "ok": True, "files": [{"path": "x.py"}], "diff": diff})
        text = rendered(record)
        self.assertIn("x.py", text)
        self.assertIn("+2 −1", text)
        self.assertNotIn("a" * 64, text)
        self.assertNotIn("+extra", text)
        fragments = tool_fragments(record, True)
        self.assertIn(diff.rstrip(), rendered(record, True).replace("    ", ""))
        self.assertIn("Edit x.py", rendered(ToolRecord("apply_patch", {"patch": diff})))
        self.assertIn(("class:diff.add", "    +extra\n"), fragments)
        self.assertIn(("class:diff.remove", "    -old\n"), fragments)

    def test_detailed_view_keeps_long_content_and_hides_internal_fields(self):
        long_arg, long_output = "argument" * 1000, "output" * 1000
        record = ToolRecord("run_command", {"command": long_arg}, {
            "ok": True, "output": long_output, "custom": {"nested": "hidden"}, "error_code": "INTERNAL"},
            review="--- a/x\n+++ b/x\n-old\n+new\n")
        text = rendered(record, True)
        self.assertIn(long_arg, text)
        self.assertIn(long_output, text)
        self.assertNotIn("nested", text)
        self.assertNotIn("INTERNAL", text)
        self.assertIn("变更预览", text)
        self.assertIn(("class:diff.add", "    +new\n"), tool_fragments(record, True))

    def test_detailed_file_tools_use_readable_rows_and_preserve_literal_content(self):
        listing = ToolRecord("list_directory", {"path": "src"}, {"ok": True, "entries": [
            {"path": "src/pkg", "type": "directory"}, {"path": "src/a.py", "type": "file"}]})
        self.assertIn(("class:path", "    src/pkg/\n"), tool_fragments(listing, True))
        self.assertIn(("class:path", "src"), tool_fragments(listing))
        search = ToolRecord("search_text", {"query": "needle"}, {"ok": True, "matches": [
            {"path": "a.py", "line": 2, "text": "**needle**", "context": [{"line": 1, "text": "before"}]}]})
        self.assertIn("a.py:2  **needle**\n      1: before", rendered(search, True))
        symbols = ToolRecord("list_symbols", {"path": "a.py"}, {"ok": True, "symbols": [["f", "function", 2, 4]]})
        self.assertIn("f · 函数 · 2–4 行", rendered(symbols, True))
        command = ToolRecord("run_command", {"command": "print-json"}, {"ok": True, "output": '{"real": 1}'})
        self.assertIn('{"real": 1}', rendered(command, True))

    def test_running_background_and_truncation_are_explicit(self):
        record = ToolRecord("poll_command", {"job_id": "job-1"}, {
            "ok": True, "status": "running", "exit_code": None, "has_more": True,
            "truncated": True, "output": "partial"})
        self.assertIn("job-1", rendered(record))
        self.assertIn("分页", rendered(record))
        self.assertEqual(tool_fragments(record)[0][0], "class:tool.running")
        record.result["output_limit_reached"] = True
        self.assertIn("未保留", rendered(record, True))

    def test_tail_conclusion_and_file_search_count_are_visible(self):
        record = ToolRecord("run_command", {"command": "tests"}, {
            "ok": False, "output": "early log", "output_tail": "FINAL FAILURE",
            "output_limit_reached": True, "next_action": "Inspect failed tests"})
        self.assertIn("FINAL FAILURE", rendered(record))
        self.assertIn("不连续", rendered(record))
        self.assertIn("early log", rendered(record, True))
        self.assertIn("Inspect failed tests", rendered(record))
        search = ToolRecord("search_text", {"query": "needle", "files_only": True}, {
            "ok": True, "files": ["a.py", "b.py"]})
        self.assertIn("2 files returned", rendered(search))

    def test_incomplete_scan_and_partial_write_are_visible(self):
        record = ToolRecord("apply_patch", {}, {"ok": False, "partial_write": True,
            "applied_files": ["x.py"], "guidance": "Read before retrying", "diff_truncated": True})
        text = rendered(record)
        self.assertIn("部分文件已写入：x.py", text)
        self.assertIn("Read before retrying", text)
        self.assertIn("diff 已截断", text)
        scan = ToolRecord("search_text", {"query": "word"}, {
            "ok": True, "matches": [], "scan_truncated": True, "skipped_files": 2, "skipped_directories": 1})
        text = rendered(scan)
        self.assertIn("扫描上限", text)
        self.assertIn("跳过 2 个无法读取的文件", text)
        self.assertIn("跳过 1 个无法扫描的目录", text)


class TerminalPreviewTests(unittest.TestCase):
    def test_restored_model_wait_keeps_source_round_and_single_output(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        messages = []
        for key, name, args, done in [('run', 'run_command', {'command': 'build'}, False),
                                      ('wait', 'poll_command', {'job_id': 'j'}, True)]:
            call = dict(id=key, function=dict(name=name, arguments=json.dumps(args)))
            messages.append(dict(role='assistant', tool_calls=[call]))
            result = dict(job_id='j', complete=done, ok=not done, exit_code=1 if done else None,
                          output='build failed' if done else '')
            messages.append(dict(role='tool', tool_call_id=key, content=json.dumps(result)))
        counts = dict(prompt=10, completion=3, cached=0, reasoning=0)
        ui.restore(messages, {'message_usage': {'0': dict(counts, round=2), '2': dict(counts, round=5)}})
        shown = ''.join(text for _, text in ui.fragments())
        self.assertIn('第 2 轮后台任务 · 失败 · exit 1', shown)
        self.assertEqual(shown.count('build failed'), 1)

    def test_command_preview_scrolls_during_json_and_execution(self):
        ui = Terminal(Redactor('private-key'), plain=True)
        ui.editor = object()
        def rows():
            return [text[4:-1] for _, text in ui.fragments(width=12) if text.startswith('  │ ')]
        def feed(command):
            ui.tool_stream(dict(index=0, id='c', name='run_command', arguments='{"command":"' + command))
        feed(r'one\ntwo\nthree\nfour\u4')
        self.assertEqual(rows(), ['two', 'three', 'four'])
        feed(r'one\ntwo\nthree\nfour\u4e00\n\"end\"')
        self.assertEqual(rows(), ['three', 'four一', '"end"'])
        feed(r'one\n\u0070rivate-')
        self.assertNotIn('private-', ''.join(rows()))
        ui.tool('run_command', {'command': 'validated'}, call_id='c')
        self.assertEqual(rows(), [])
        ui.current_tool.live_status = dict(status='running', output='old\n一二三四五六七八九十')
        ui._changed()
        self.assertEqual(rows(), ['一二三四', '五六七八', '九十'])
        self.assertEqual(ui.current_tool.args, {'command': 'validated'})

    def test_restored_thought_wraps_without_elapsed_and_expands(self):
        ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        ui.restore([dict(role='assistant', reasoning_summary='abcdefgh中间内容12345678', content='ok')])
        def text():
            return ''.join(t for _, t in ui.fragments(width=12))
        self.assertIn('  │ abcdefgh\n  │ …\n  │ 12345678', text())
        ui.toggle_record(ui.events[0])
        self.assertIn('中间内容', text())


if __name__ == "__main__":
    unittest.main()
