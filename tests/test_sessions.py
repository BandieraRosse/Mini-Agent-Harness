import copy
import json
import tempfile
import unittest
from tests.storage_case import StorageCase
from pathlib import Path
from unittest.mock import patch

from miniagent.security import Redactor
from miniagent.sessions import Session, validate_and_repair


def tool_message(*ids):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": "run_command", "arguments": '{"command":"example"}'}}
        for call_id in ids]}


class SessionTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.session = Session(self.workspace, "deepseek", "fake-model", redact=Redactor("test-secret-key"))
        self.addCleanup(self.session.close)

    def reopen(self):
        self.session.close()
        restored = Session(self.workspace, "deepseek", "fake-model").load(self.session.data["id"])
        self.addCleanup(restored.close)
        return restored

    def test_legacy_deepseek_responses_restore_respects_explicit_display_flag(self):
        item = {"role": "assistant", "reasoning_content": "step", "content": "done",
                "responses_items": [{"type": "reasoning", "content": [{"type": "reasoning_text", "text": "step"}]}]}
        self.session.append(item)
        self.session.append(dict(item, deepseek_thinking=False))
        saved = self.reopen().messages
        self.assertTrue(saved[0]["deepseek_thinking"])
        self.assertFalse(saved[1]["deepseek_thinking"])

    def test_request_usage_survives_journal_recovery(self):
        self.session.append({"role": "user", "content": "work"})
        self.session.record_traffic(100, 200)
        self.session.record_usage({"input_tokens": 100, "output_tokens": 10}, compact=True)
        self.session.record_traffic(300, 500)
        self.session.record_usage({"prompt_tokens": 50, "completion_tokens": 25})
        self.session.append({"role": "assistant", "content": "done"})
        totals = self.reopen().data["usage"]
        self.assertEqual((totals["prompt"], totals["completion"]), (150, 35))
        self.assertEqual((totals["sent_bytes"], totals["received_bytes"]), (400, 700))
        self.assertEqual(totals["compression"]["prompt"], 100)
        self.assertTrue(totals["cached_missing"])

    def test_per_message_usage_journal_and_validation(self):
        self.session.append({"role": "user", "content": "work"})
        counts = dict(prompt=10, completion=2, cached=0, reasoning=None)
        self.session.append({"role": "assistant", "content": "done"}, counts=counts)
        restored = self.reopen()
        self.assertEqual(restored.data["message_usage"], {"1": counts})
        restored.data["message_usage"]["1"]["prompt"] = -1
        restored.save()
        with self.assertRaisesRegex(ValueError, "message usage"):
            Session(self.workspace, "deepseek", "test", save=False).load("latest")

    def test_legacy_window_counts_survive_new_boundary_without_guessing_tokens(self):
        from miniagent import window_usage
        from miniagent.panels import Panel
        del self.session.data['current_window']
        self.session.data.update(compact_round=2, usage={'prompt': 400})
        self.session.append(dict(role='user', content='old'))
        restored = self.reopen()
        self.assertEqual(window_usage.count(restored.data), 2)
        restored.record_usage({'input_tokens': 10})
        restored.data.update(window_usage.checkpoint(restored.data))
        panel = Panel('windows', str)
        window_usage.show(panel, restored.data)
        self.assertIn('#4 当前  0', panel.text())
        self.assertIn('#3  1+未知  10+未知', panel.text())
        self.assertNotIn('400', panel.text())

    def test_old_session_marks_historical_usage_unknown(self):
        del self.session.data["usage"]
        self.session.append({"role": "user", "content": "old"})
        totals = self.reopen().data["usage"]
        self.assertTrue(totals["partial_history"])

    def test_usage_by_turn_survives_checkpoint_and_incremental_recovery(self):
        for start in (0, 2):
            self.session.data["active_turn"] = {"start": start, "jobs": []}
            self.session.append({"role": "user", "content": "work"})
            self.session.record_usage({"input_tokens": 40}, compact=True)
            self.session.record_usage({"prompt_tokens": start, "completion_tokens": 5})
            self.session.record_usage({"input_tokens": 20}, compact=True, manual=True)
            self.session.append({"role": "assistant", "content": "done"})
            if not start:
                self.session.save()
        data = self.reopen().data
        self.assertEqual(data["usage"]["prompt"], 122)
        self.assertEqual(data["turn_usage"]["0"]["prompt"], 40)
        second = data["turn_usage"]["2"]
        self.assertEqual((second["prompt"], second["requests"], second["compactions"]), (42, 2, 1))
        self.assertTrue(second["completion_missing"])
        self.assertNotIn("turn_usage", json.dumps(data["messages"]))

    def test_invalid_turn_usage_is_rejected(self):
        self.session.append({"role": "user", "content": "work"})
        for row in ({"requests": True}, {"requests": 1, "prompt": -1}, {"requests": 1, "compactions": 2}):
            self.session.data["turn_usage"] = {"0": row}
            self.session.save()
            with self.assertRaises(ValueError):
                Session(self.workspace, "deepseek", "fake-model", save=False).load("latest")

    def test_crash_checkpoint_repairs_all_unrecorded_outcomes_without_replay(self):
        self.session.data["status"] = "running"
        self.session.append({"role": "user", "content": "run three commands"})
        self.session.append(tool_message("a", "b", "c"))
        original = {"role": "tool", "tool_call_id": "a", "content": '{"ok":true,"output":"done"}'}
        self.session.append(original)
        restored = self.reopen()
        self.assertEqual(restored.data["status"], "interrupted")
        outputs = restored.messages[2:]
        self.assertEqual([item["tool_call_id"] for item in outputs], ["a", "b", "c"])
        self.assertEqual(outputs[0], original)
        for output in outputs[1:]:
            result = json.loads(output["content"])
            self.assertFalse(result["ok"])
            self.assertTrue(result["interrupted"])
            self.assertIn("do not replay", result["error"])
        self.assertEqual(validate_and_repair(restored.messages), restored.messages)
        self.assertEqual(Session(self.workspace, "deepseek", "fake-model", save=False).load("latest").messages, restored.messages)

    def test_no_save_and_no_save_resume_never_write(self):
        self.session.append({"role": "user", "content": "original"})
        original = self.session.path.read_bytes()
        memory = Session(self.workspace, "deepseek", "fake-model", save=False)
        memory.load(self.session.data["id"])
        memory.append({"role": "user", "content": "memory only"})
        memory.repair()
        self.assertEqual(self.session.path.read_bytes(), original)
        self.assertEqual(len(list(self.session.directory.iterdir())), 1)
        other = self.workspace / "another"
        other.mkdir()
        transient = Session(other, "deepseek", "fake-model", save=False)
        transient.append({"role": "user", "content": "hello"})
        transient.save()
        self.assertFalse((other / ".miniagent").exists())

    def test_secrets_redacted_in_messages_metadata_and_nested_tool_arguments(self):
        self.session.append({"role": "user", "content": "test-secret-key"})
        message = tool_message("call-a")
        message["tool_calls"][0]["function"]["arguments"] = '{"command":"echo test-secret-key"}'
        message["reasoning_content"] = "test-secret-key"
        self.session.append(message)
        self.session.data["summary"] = "test-secret-key"
        self.session.repair()
        text = self.session.path.read_text(encoding="utf-8")
        self.assertNotIn("test-secret-key", text)
        self.assertNotIn("test-secret-key", json.dumps(self.session.messages))
        self.assertIn("[REDACTED]", text)

    def test_atomic_save_failure_preserves_previous_checkpoint_and_cleans_temp(self):
        self.session.append({"role": "user", "content": "safe checkpoint"})
        old = self.session.path.read_bytes()
        with patch("miniagent.sessions.os.replace", side_effect=OSError("disk unavailable")):
            self.session.append({"role": "user", "content": "new journaled message"})
            with self.assertRaises(OSError):
                self.session.save()
        self.assertEqual(self.session.path.read_bytes(), old)
        self.assertEqual(list(self.session.directory.glob(".checkpoint-*")), [])
        restored = Session(self.workspace, 'deepseek', 'fake-model', save=False).load(self.session.data['id'])
        self.assertEqual(restored.messages[-1]['content'], 'new journaled message')

    def test_journal_avoids_full_rewrite_recovers_partial_tail_and_redacts(self):
        self.session.append({'role': 'user', 'content': 'initial'})
        checkpoint = self.session.path.read_bytes()
        self.session.append({'role': 'assistant', 'content': 'test-secret-key', 'phase': 'commentary'})
        self.assertEqual(self.session.path.read_bytes(), checkpoint)
        journal = self.session.path.with_suffix('.jsonl')
        self.assertNotIn(b'test-secret-key', journal.read_bytes())
        with journal.open('ab') as stream:
            stream.write(b'{"seq":2,"message":"\xe4\xb8')
        restored = self.reopen()
        self.assertEqual(len(restored.messages), 2)
        self.assertEqual(restored.messages[-1]['content'], '[REDACTED]')
        self.assertFalse(journal.exists())

    def test_journal_checkpoint_leftovers_do_not_duplicate_messages(self):
        self.session.append({'role': 'user', 'content': 'initial'})
        self.session.append({'role': 'assistant', 'content': 'answer'})
        journal = self.session.path.with_suffix('.jsonl')
        old_records = journal.read_bytes()
        self.session.save()
        journal.write_bytes(old_records)
        restored = self.reopen()
        self.assertEqual(len(restored.messages), 2)

    def test_complete_corrupt_journal_record_is_not_silently_ignored(self):
        self.session.append({'role': 'user', 'content': 'initial'})
        journal = self.session.path.with_suffix('.jsonl')
        self.session.close()
        for content in (b'bad json\n', b'{"seq":3,"state":{},"message":{}}\n'):
            journal.write_bytes(content)
            with self.assertRaises(ValueError):
                Session(self.workspace, 'deepseek', 'fake-model').load(self.session.data['id'])

    def test_periodic_snapshot_contains_all_journal_messages(self):
        for number in range(34):
            self.session.append({'role': 'user', 'content': str(number)})
        checkpoint = json.loads(self.session.path.read_text(encoding='utf-8'))
        self.assertEqual(len(checkpoint['messages']), 33)
        restored = Session(self.workspace, 'deepseek', 'fake-model', save=False).load(self.session.data['id'])
        self.assertEqual(restored.messages, self.session.messages)

    def test_malformed_pairings_rejected(self):
        messages = [[{"role": "tool", "tool_call_id": "a", "content": "{}"}],
                    [tool_message("a", "a")],
                    [tool_message("a"), {"role": "tool", "tool_call_id": "b", "content": "{}"}],
                    [{"role": "assistant", "tool_calls": 7}],
                    [{"role": [], "content": "wrong type"}],
                    [{"role": "user", "content": None}]]
        for value in messages:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_and_repair(value)

    def test_corrupt_session_files_fail_cleanly_and_do_not_replace_live_session(self):
        self.session.append({"role": "user", "content": "original"})
        original = copy.deepcopy(self.session.data)
        wrong_boundary = copy.deepcopy(original)
        wrong_boundary["messages"] = [tool_message("a"), {"role": "tool", "tool_call_id": "a", "content": "{}"}]
        wrong_boundary["context_start"] = 1
        for value in ([], {**original, "workspace": []}, wrong_boundary, {**original, "context_start": True}):
            self.session.path.write_text(json.dumps(value), encoding="utf-8")
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.session.load(original["id"])
            self.assertEqual(self.session.data, original)

    def test_missing_optional_memory_fields_receive_defaults(self):
        self.session.append({"role": "user", "content": "old session"})
        data = copy.deepcopy(self.session.data)
        del data["summary"]
        del data["context_start"]
        self.session.path.write_text(json.dumps(data), encoding="utf-8")
        restored = self.reopen()
        self.assertEqual(restored.active_messages(), data["messages"])

    def test_session_listing_skips_damaged_files_and_redacts_titles(self):
        self.session.append({"role": "user", "content": "working"})
        for name, value in (("array", []), ("null-title", {"messages": [{"role": "user", "content": None}]}),
                            ("wrong-time", {"messages": [], "updated_at": None})):
            (self.session.directory / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual(len(self.session.list_saved()), 1)
        self.assertEqual(self.session.list_saved()[0]["title"], "working")


if __name__ == "__main__":
    unittest.main()
