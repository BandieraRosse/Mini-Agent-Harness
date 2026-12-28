import importlib.util
import json
import unittest

from miniagent.compaction import history_index
from miniagent.sessions import Session
from miniagent.budget import parse_observation
from tests.compaction_case import CompactionCase


class CompactionReportTests(CompactionCase):
    def test_full_decision_trace_reopens_at_original_boundary(self):
        from miniagent.ui import Terminal
        from miniagent.compact_display import CompactRecord
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.raw.append(dict(role="user", content="request"))
        self.command("compiler output", debug="local metadata")
        self.reply("original summary", keep=[1, 99, dict(id=3, ranges=[[0, 2]]), "unsafe payload"],
                   users=[dict(id=1, ranges=[])])
        first = self.client.complete.return_value
        self.reply("unused", keep=[3, 3])
        self.client.complete.side_effect = [first, self.client.complete.return_value]
        self.agent.compact(True)
        report, = ui.events
        ui.toggle_record(report)
        shown = "".join(t for _, t in ui.fragments(width=130))
        for label in ("首次建议保留 4 项", "无效 4 项", "纠正", "用户保护已保留", "编号无效",
                      "0–2 行", "行号范围无效", "选择格式无效", "重复编号", "裁剪", "近期已覆盖 1 条"):
            self.assertIn(label, shown)
        self.assertLess(shown.index("模型建议"), shown.index("上下文摘要"))
        self.assertNotIn("unsafe payload", shown)
        saved = json.dumps(self.session.data["compact_reports"])
        for text in ("compiler output", "local metadata", "unsafe payload", "unused"):
            self.assertNotIn(text, saved)
        self.session.append(dict(role="user", content="next task"))
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_messages(), self.session.active_messages())
        self.assertNotIn("keep_items", str(restored.active_messages()))
        ui.restore(restored.messages, restored.data)
        previous = ui.events[-2]
        self.assertIsInstance(previous, CompactRecord)
        self.assertFalse(previous.expanded)
        self.assertEqual(previous._choice_rows(), report._choice_rows())
        ui.toggle_record(previous)
        ui.fragments()
        ui.toggle_record(previous.messages[3])
        text = "".join(t for _, t in ui.fragments())
        self.assertIn("收起 #3", text)
        self.assertNotIn("local metadata", text)
        self.assertEqual(self.client.complete.call_count, 2)

    def test_repeated_reports_restore_only_then_visible_lines_and_fallback(self):
        from dataclasses import replace
        from miniagent.compact_display import restore_reports
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.command("hidden first\nvisible\nhidden last")
        self.reply("first", keep=[dict(id=2, ranges=[[2, 2]])])
        self.agent.compact(True)
        self.reply("second", keep=[2])
        self.agent.compact(True)
        self.client.complete.side_effect = TimeoutError("private failure")
        self.agent.compact(True)
        records = self.session.data["compact_reports"]
        self.assertNotIn("private failure", str(records))
        records.insert(1, {"boundary": 12345})
        reports = restore_reports(self.session.data, str)[2]
        self.assertEqual([r.memory for r in reports], ["first", "second", ""])
        self.assertIn("hidden first", reports[0].archive_detail(2))
        self.assertIn("visible", reports[1].archive_detail(2))
        self.assertNotIn("hidden", reports[1].archive_detail(2))
        self.assertEqual(reports[2].fallback, "TimeoutError")

    def test_all_rejected_choices_still_have_a_panel(self):
        from miniagent.compact_display import restore_reports
        self.raw.append(dict(role="user", content="protected"))
        self.reply(keep=[1, 77])
        self.agent.compact(True)
        report, = restore_reports(self.session.data, str)[1]
        text = "".join(t for _, t in report.fragments(True, 100))
        for label in ("原文选择降级", "未请求纠正", "模型建议 · 共 2 项 · 采纳 0 条",
                      "用户保护已保留", "编号无效", "77"):
            self.assertIn(label, text)

    def test_live_report_expands_then_folds_and_keeps_details(self):
        from miniagent.ui import Terminal
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.raw.append({'role': 'assistant', 'content': 'line one | more\nline two'})
        self.reply('remember this', keep=[{'id': 1, 'ranges': [[1, 2]]}])
        response = self.client.complete.return_value
        response['usage'] = {'prompt_tokens': 6083, 'completion_tokens': 1237}

        def shown():
            return ''.join(text for _, text in ui.fragments())

        def complete(*args, **kwargs):
            self.assertIn('正在生成摘要', shown())
            self.assertIn('line one | more', shown())
            ui.toggle_record(ui.events[0])
            self.assertNotIn('消息索引', shown())
            ui.toggle_record(ui.events[0])
            return response

        self.client.complete.side_effect = complete
        self.agent.compact(True)
        report, = ui.events
        self.assertIn('上下文已压缩', shown())
        self.assertNotIn('消息索引', shown())
        self.assertEqual(shown().count('压缩请求用量'), 1)
        ui.toggle_record(report)
        self.assertIn('内容预览', shown())
        self.assertIn('处理结果', shown())
        self.assertIn('手动压缩', shown())
        self.assertLess(shown().index('remember this'), shown().index('消息索引'))
        ui.toggle_record(report.sections['index'])
        self.assertNotIn('内容预览', shown())
        self.assertIn('处理结果', shown())
        ui.toggle_record(report)
        ui.toggle_record(report)
        self.assertIn('内容预览', shown())
        self.assertNotIn('第 1–2 行', shown())
        for label in ('手动压缩', '消息索引', '全文保留', '压缩请求用量', '6,083', '1,237', 'remember this'):
            self.assertIn(label, shown())
        self.assertNotIn('本次请求用量', shown())
        ui.toggle_details()
        ui.toggle_details()
        self.assertIn('remember this', shown())
        ui.toggle_record(report)
        self.assertNotIn('remember this', shown())
        self.client.complete.assert_called_once()

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
    def test_index_previews_toggle_visible_content_independently(self):
        from miniagent.ui import Terminal
        from miniagent.terminal_layout import fold_rows
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.raw.append(dict(role="assistant", content="a"*200 + "middle secret-value " + "z"*200,
                             reasoning_content="private-reasoning"))
        self.session.redact.add("secret-value")
        self.command("command-output", debug="local-only")
        self.reply()
        self.agent.compact(True)
        report, = ui.events
        ui.toggle_record(report)

        def screen():
            return "".join(t for _, t in ui.fragments(width=24))

        self.assertNotIn("middle", screen())
        first = report.messages[1]
        ui.toggle_record(first)
        self.assertIn("middle [REDACTED]", screen())
        for token in ("private-reasoning", "secret-value", "local-only"):
            self.assertNotIn(token, screen())
        targets = fold_rows(ui.fragments(width=24), ui._fold_targets)
        self.assertTrue(any(r.event is first and r.clickable and y > r.heading
                            for y, r in targets.items() if y < r.heading + first.summary_rows))
        ui.toggle_record(report.messages[3])
        self.assertIn("middle", screen())
        self.assertIn("command-output", screen())
        self.assertNotIn("local-only", screen())
        ui.toggle_details()
        ui.toggle_record(first)
        self.assertNotIn("middle", screen())
        self.assertTrue(report.messages[3].expanded)
        self.client.complete.assert_called_once()

    def test_plain_terminal_displays_model_strategy(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from miniagent.ui import Terminal
        self.raw.append({"role": "assistant", "content": "old analysis"})
        self.raw.append({"role": "user", "content": "request"})
        self.reply("handoff text", keep=[{"id": 1}], states={"resolved": [2]})
        self.agent.ui = Terminal(self.session.redact, plain=True)
        self.agent.ui.detailed = True
        output = StringIO()
        with redirect_stdout(output):
            self.agent.compact(True)
        text = output.getvalue()
        for token in ("消息索引", "模型", "正在生成摘要", "handoff text", "保留原文",
                      "用户·已解决", "用户原文目标", "累计成功 1 次", "手动压缩", "已保留 · 近期消息", "上下文已就绪"):
            self.assertIn(token, text)
        args, kwargs = self.client.complete.call_args
        self.assertEqual([t["function"]["name"] for t in kwargs["tools"]], ["compact_context"])
        self.assertEqual(kwargs["compaction_limit"], 5000)
        self.assertEqual(args[0][:-1], self.raw)
        self.assertNotIn("compact_context", str(self.agent.tools.schemas))

    def test_full_ranges_preserve_command_projection_and_call_pair(self):
        from dataclasses import replace
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.command("gcc 16.2")
        self.reply(keep=[dict(id=2, ranges=[[1, 1]])])
        self.agent.compact(True)
        request = self.client.complete.call_args.args[0]
        for token in ("gcc --version", "exit 0", "gcc 16.2"):
            self.assertIn(token, request[-1]["content"])
        self.assertNotIn("abcd12345678", str(request))
        self.assertNotIn("job_id", str(self.agent.request_messages()))
        self.assertIn("job_id", self.raw[1]["content"])
        self.assertEqual(self.session.active_refs(), {1: None, 2: None})
        self.assertEqual(self.agent.ui.compaction.call_args.kwargs["sources"], {1: "调用配对", 2: "模型选取"})

    def test_partial_tool_lines_roundtrip_and_stay_private(self):
        from dataclasses import replace
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0)
        self.command("hidden first\nvisible\nhidden last")
        self.reply(keep=[dict(id=2, ranges=[[2, 2]])])
        self.agent.compact(True)
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_refs()[2], [[2, 2]])
        self.assertEqual(restored.active_messages(), self.session.active_messages())
        tool, body = next(parse_observation(m["content"]) for m in self.agent.request_messages() if m["role"] == "tool")
        self.assertNotIn("job_id", tool)
        self.assertEqual(body, "[lines 2-2]\nvisible\n")
        self.reply(keep=[dict(id=2, ranges=[[1, 3]])])
        self.agent.compact(True)
        self.assertNotIn("hidden", str(self.client.complete.call_args.args[0]))
        self.assertNotIn(2, self.session.active_refs())

    def test_legacy_json_range_restores_whole_output(self):
        self.command("first\nsecond")
        self.session.data.update(context_refs=[[1, None], [2, [[1, 1]]]], context_start=2)
        self.session.save()
        restored = Session(self.session.workspace, "deepseek", "test", save=False).load(self.session.data["id"])
        self.addCleanup(restored.close)
        self.assertEqual(restored.active_refs(), {1: None, 2: None})
        self.assertEqual(restored.active_messages(), self.raw)

    def test_usable_jobs_remain_in_index(self):
        for options in ({"complete": False, "exit_code": None}, {"truncated": True}, {"has_more": True}):
            self.raw.clear()
            self.command("log", **options)
            index = history_index(self.raw, self.session.active_refs(), self.agent.compaction_budgets)
            self.assertIn("abcd12345678", index)
            self.assertNotIn("arguments", index)

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "prompt-toolkit is not installed")
    def test_retention_colors_and_actual_budget_outcome(self):
        from dataclasses import replace
        from miniagent.ui import Terminal
        from miniagent.terminal_layout import fold_rows
        ui = self.agent.ui = Terminal(self.session.redact, plain=True)
        ui.editor = object()
        self.agent.compaction_budgets = replace(self.agent.compaction_budgets, recent=0, keep=500)
        self.raw.append(dict(role="assistant", content="x" * 2000))
        self.command("bad input", ok=False, exit_code=1)
        self.reply(keep=[dict(id=3), dict(id=1)])
        self.agent.compact(True)
        report, = ui.events
        ui.toggle_record(report)
        targets = fold_rows(ui.fragments(), ui._fold_targets)
        for section in report.sections.values():
            self.assertTrue(any(row.event is section and row.clickable for row in targets.values()))
            self.assertTrue(section.expanded)
        fragments = ui.fragments(width=120)
        self.assertIn(("class:tool.success", "全文保留 · 调用配对"), fragments)
        self.assertIn(("class:tool.muted", "仅归档"), fragments)
        self.assertIn(("class:tool.muted", "未保留 · 超出预算"), fragments)
        text = "".join(value for _, value in fragments)
        self.assertIn("✗ exit 1 · bad input", text)
        self.assertNotIn("超出近期原文预算", text)
        self.assertIn("采纳 1 条", text)
        self.assertIn("仅归档", "".join(t for _, t in ui.fragments(width=24)))

    def test_file_previews_show_paths_ranges_counts_and_changes(self):
        from miniagent.compaction import excerpt
        from miniagent.history_preview import description
        cases = [
            ("read_file", {"path": "main.py", "offset": 8},
             {"path": "main.py", "content": "8: a\n9: b", "offset": 8, "total_lines": 10},
             "main.py", "第 8–9 行"),
            ("search_text", {"query": "hello", "path": "src"},
             {"matches": [{"text": "hello"}]}, "hello src", "1 处匹配"),
            ("apply_patch", {"patch": "*** Begin Patch\n*** Update File: main.py\n*** End Patch"},
             {"files": [{"path": "main.py"}], "diff": "--- a/main.py\n+++ b/main.py\n-old\n+new"},
             "main.py", "1 个文件 · +1 −1"),
        ]
        for name, args, result, call_text, result_text in cases:
            call = {"function": {"name": name, "arguments": json.dumps(args)}}
            self.assertIn(call_text, description({"tool_calls": [call]}, None))
            message = {"role": "tool", "content": json.dumps({"ok": True, **result})}
            self.assertIn(result_text, description(message, name))
            if name == "read_file":
                selected = excerpt(message, [[2, 2]])
                self.assertIn("9: b", description(selected, name))
                self.assertNotIn("8: a", selected["content"])

    def test_adjacent_ranges_cover_whole_body(self):
        from miniagent.compaction import validated
        self.raw.append({"role": "assistant", "content": "line one\nline two"})
        items = [{"id": 1, "ranges": [[2, 2], [1, 1]]}]
        self.assertEqual(validated(items, self.raw, {1: None}, False, 1000, []), {1: None})

    def test_stale_reads_joint_history_and_disk_mtime_deprioritization(self):
        from dataclasses import replace
        import os
        from miniagent.budget import model_observation, parse_observation
        from miniagent.compaction import CompactPlan, apply_plan, check_view
        from miniagent.stale_reads import stale_read_ids
        from miniagent.tools import ToolRegistry

        workspace = self.session.workspace
        edited = workspace / "edited.py"
        external = workspace / "external.py"
        paged = workspace / "paged.py"
        edited.write_text("\n".join(f"e{i} = {i}" for i in range(1, 25)) + "\n", encoding="utf-8")
        external.write_text("\n".join(f"x{i} = {i}" for i in range(1, 25)) + "\n", encoding="utf-8")
        paged.write_text("\n".join(f"p{i} = {i}" for i in range(1, 15)) + "\n", encoding="utf-8")
        tools = ToolRegistry(workspace, None, lambda *_: True, lambda s: s)

        r_edited = tools.execute("read_file", {"path": "edited.py"})
        r_external = tools.execute("read_file", {"path": "external.py"})
        r_page1 = tools.execute("read_file", {"path": "paged.py", "offset": 1, "limit": 5})
        r_page2 = tools.execute("read_file", {"path": "paged.py", "offset": 6, "limit": 5})
        r_page3 = tools.execute("read_file", {"path": "paged.py", "offset": 11, "limit": 5})
        r_page1_again = tools.execute("read_file", {"path": "paged.py", "offset": 1, "limit": 6})
        self.assertIsInstance(r_edited["mtime_ns"], int)
        # mtime_ns stays archive-only and is stripped from model observations.
        proj_meta, _ = parse_observation(model_observation(
            {"role": "tool", "tool_call_id": "r1", "content": json.dumps(r_edited)}, "read_file")["content"])
        self.assertNotIn("mtime_ns", proj_meta)

        edit_res = tools.execute("edit_file", {"path": "edited.py", "edits": [{"old_text": "e1 = 1", "new_text": "e1 = 99"}]})
        self.assertTrue(edit_res["ok"])
        # Simulate external edit (mtime changed on disk without any edit_file in history).
        external.write_text("externally modified\n", encoding="utf-8")
        bumped = r_external["mtime_ns"] + 2_000_000_000
        os.utime(external, ns=(bumped, bumped))

        def call_msg(cid, name, args):
            return {"role": "assistant", "content": None,
                    "tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}

        def tool_msg(cid, payload):
            return {"role": "tool", "tool_call_id": cid, "content": json.dumps(payload)}

        raw = [
            {"role": "user", "content": "fix files"},
            {"role": "assistant", "content": "important fresh analysis"},
            call_msg("r_ed", "read_file", {"path": "edited.py"}), tool_msg("r_ed", r_edited),
            call_msg("r_ex", "read_file", {"path": "external.py"}), tool_msg("r_ex", r_external),
            call_msg("r_p1", "read_file", {"path": "paged.py", "offset": 1, "limit": 5}), tool_msg("r_p1", r_page1),
            call_msg("r_p2", "read_file", {"path": "paged.py", "offset": 6, "limit": 5}), tool_msg("r_p2", r_page2),
            call_msg("r_p1b", "read_file", {"path": "paged.py", "offset": 1, "limit": 6}), tool_msg("r_p1b", r_page1_again),
            call_msg("ed", "edit_file", {"path": "edited.py"}), tool_msg("ed", edit_res),
            # Mixed group: one stale read + one fresh read in parallel.
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "mix_s", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"external.py"}'}},
                {"id": "mix_f", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"paged.py","offset":11,"limit":5}'}},
            ]},
            tool_msg("mix_s", r_external),
            tool_msg("mix_f", r_page3),
        ]
        refs = {i: None for i in range(1, len(raw) + 1)}
        stale = stale_read_ids(raw, refs, workspace)
        # IDs: 4=r_ed (edited), 6=r_ex (disk mtime), 8=r_p1 (superseded by r_p1b), 16=mix_s (disk mtime)
        # Fresh: 10=r_p2 (disjoint range), 12=r_p1b (latest), 17=mix_f (fresh)
        self.assertEqual(stale, {4, 6, 8, 16})

        index = history_index(raw, refs, self.agent.compaction_budgets, stale=stale)
        self.assertIn("4 | T |", index)
        self.assertIn("read_file [stale]", index)

        dropped = []
        budgets = replace(self.agent.compaction_budgets, recent=1200)
        view, _ = apply_plan(raw, refs, CompactPlan({}, {}, False, budgets, frozenset(stale)), lambda _: True, dropped)
        # Pure stale read groups (3-4, 5-6, 7-8) are skipped from automatic recent; fresh analysis (2) is retained.
        self.assertNotIn(4, view)
        self.assertNotIn(6, view)
        self.assertNotIn(8, view)
        self.assertIn(2, view)
        # Mixed group keeps pairing valid and trims stale read (16) to a 1-line stub.
        self.assertEqual(view[16], [[1, 1]])
        self.assertIsNone(view[17])
        check_view(raw, list(view.items()), len(raw))
        # Explicit model keep still overrides automatic de-prioritization when requested.
        kept_view, _ = apply_plan(raw, refs, CompactPlan({4: None}, {}, False, budgets, frozenset(stale)), lambda _: True, [])
        self.assertIn(4, kept_view)
        check_view(raw, list(kept_view.items()), len(raw))
