import copy
import io
import json
import tempfile
import unittest
from tests.storage_case import StorageCase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from miniagent.api import APIError, ChatClient
from miniagent.config import Config
from miniagent.budget import estimate_tokens, model_observation, parse_observation, preview_result
from miniagent.core import Agent
from miniagent.security import Redactor
from miniagent.sessions import Session, read_checkpoint, validate_and_repair
from miniagent.processes import ProcessManager
from miniagent.tools import ToolRegistry


def completion(content="done", calls=None):
    message = {"role": "assistant", "content": content, "phase": "commentary" if calls else "final_answer"}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}], "usage": {}}


def call(call_id, arguments="{}", name="example_tool"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class ScriptedClient:
    def __init__(self, responses):
        self.config = SimpleNamespace(model="fake-model")
        self.responses = iter(responses)
        self.requests = []

    def complete(self, messages, tools=None, on_text=None, stream=True, on_tool=None, *,
                 on_summary=None, on_thinking=None, on_reasoning=None, phase_diagnostics=False, compaction_limit=None):
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools, "stream": stream})
        if phase_diagnostics:
            self.requests[-1]["phase_diagnostics"] = True
        result = next(self.responses)
        if isinstance(result, BaseException):
            raise result
        content = result["choices"][0]["message"].get("content")
        if on_text and content:
            on_text(content)
        return copy.deepcopy(result)


class AgentTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.session = Session(self.workspace, "deepseek", "fake-model", redact=Redactor("test-secret-key"))
        self.addCleanup(self.session.close)
        self.tools = SimpleNamespace(schemas=[], execute=Mock(return_value={"ok": True}))
        self.ui = Mock(take_pending_inputs=Mock(return_value=[]))

    def agent(self, *responses, **kwargs):
        client = ScriptedClient(responses)
        return Agent(client, self.session, self.tools, [], self.ui, **kwargs)

    def test_project_history_once_per_request_and_refresh_after_tool_observation(self):
        agent = self.agent(completion(None, [call("inspect")]), completion(), completion())
        agent.request_messages = Mock(wraps=agent.request_messages)
        self.assertTrue(agent.run("first"))
        self.assertEqual(agent.request_messages.call_count, 2)
        first, second = agent.client.requests
        self.assertEqual(first["messages"], [{"role": "user", "content": "first"}])
        self.assertEqual(second["messages"][-1]["tool_call_id"], "inspect")
        self.assertEqual(json.loads(second["messages"][-1]["content"]), {"ok": True})
        self.assertTrue(agent.run("follow up"))
        self.assertEqual(agent.request_messages.call_count, 3)
        self.assertEqual(agent.client.requests[-1]["messages"][-1]["content"], "follow up")

    def test_automatic_compaction_respects_experiment_overrides_and_clears_projection(self):
        agent = self.agent(completion())
        agent.compact = Mock(return_value=False)
        self.assertTrue(agent.run("inspect"))
        agent.compact.assert_called_once_with()
        self.assertEqual(agent.client.requests[-1]["messages"][-1]["content"], "inspect")
        agent.compact.side_effect = ValueError("compaction failed")
        with self.assertRaisesRegex(ValueError, "compaction failed"):
            agent.run("next")
        self.assertIsNone(agent._sized_projection)

    def test_plan_restore_displays_snapshot_without_executing_steps(self):
        from miniagent.ui import Terminal
        approve = Mock()
        manager = SimpleNamespace(completion_blockers=lambda: [], cancel_event=None)
        self.tools = ToolRegistry(self.workspace, manager, approve, Redactor())
        self.tools.update_plan_enabled = True
        args = json.dumps(dict(plan=[dict(step="检查调用方", status="in_progress")]))
        agent = self.agent(completion("", [call("plan1", args, "update_plan")]), completion())
        self.assertTrue(agent.run("跟踪计划"))
        restored = Session(self.workspace, "deepseek", "fake-model", save=False).load("latest")
        ui = Terminal(Redactor(), plain=True)
        ui.restore(restored.messages, restored.data)
        text = "".join(t for _, t in ui.fragments())
        self.assertIn("检查调用方", text)
        self.assertIn("进行中", text)
        self.assertIn("0/1", text)
        self.assertEqual(agent.client.requests[-1]["messages"][-1]["tool_call_id"], "plan1")
        approve.assert_not_called()

    def test_prompt_changes_with_tools_and_preserves_project_instructions(self):
        from miniagent.context import fixed_messages
        from miniagent.tools.registry import SCHEMAS
        agent = self.agent()
        agent.fixed = fixed_messages(self.workspace)
        project = {"role": "system", "content": "## Web sources\nProject rule"}
        agent.fixed.append(project)
        original = copy.deepcopy(agent.fixed)
        short = agent.request_messages()
        self.assertEqual(short[-1], project)
        self.assertIn("## Permissions", short[0]["content"])
        for title in ("Planning", "Editing", "Web sources", "Skills", "Background tasks"):
            self.assertNotIn("## " + title, short[0]["content"])
        self.tools.schemas = SCHEMAS
        self.assertEqual(agent.request_messages(), original)
        self.assertEqual(agent.fixed, original)

    def test_prompt_selects_only_visible_capabilities(self):
        from miniagent.prompts import active_instructions, instruction
        from miniagent.tools.registry import SCHEMAS
        full = instruction("instructions")
        self.assertLessEqual(estimate_tokens(full), 2000)
        fixed = [{"role": "system", "content": full + "\n\nWorkspace: example"}]
        cases = {"Planning": "update_plan", "Skills": "read_skill", "Editing": "edit_file",
                 "Background tasks": "run_command", "Web sources": "web_fetch"}
        for title, name in cases.items():
            with self.subTest(name=name):
                schemas = [s for s in SCHEMAS if s["function"]["name"] == name]
                text = active_instructions(fixed, schemas)[0]["content"]
                self.assertEqual([key for key in cases if f"## {key}\n" in text], [title])
                self.assertIn("## Permissions", text)
                self.assertTrue(text.endswith("Workspace: example"))
                self.assertNotIn("No newline at end of file", text)

    def test_responses_preview_reconciles_once_after_validation_and_redacts(self):
        from miniagent.ui import Terminal
        ui = self.ui = Terminal(Redactor("test-secret-key"), plain=True)
        ui.editor = object()
        agent = self.agent()
        agent.client.config.uses_responses = True
        def request(*args, on_text, **kwargs):
            on_text("preview test-secret-")
            self.assertIn("preview", ui.stream_record.text)
            self.assertNotIn("test-secret", ui.stream_record.text)
            on_text("key")
            self.assertIn("[REDACTED]", ui.stream_record.text)
            self.assertEqual(len(self.session.messages), 1)
            result = completion("confirmed")
            result['choices'][0]['message']['reasoning_summary'] = 'public'
            return result
        agent.client.complete = request
        self.assertTrue(agent.run("work"))
        for restored in (False, True):
            if restored:
                ui.restore(self.session.messages)
            shown = "".join(t for _, t in ui.fragments())
            self.assertNotIn("preview", shown)
            self.assertEqual(shown.count("confirmed"), 1)
            self.assertEqual(shown.count("public"), 1)
            self.assertLess(shown.index("public"), shown.index("confirmed"))

    def test_responses_interruption_preserves_streamed_text_without_accepting_tools(self):
        from miniagent.ui import Terminal
        for exception in (APIError("EOF"), KeyboardInterrupt()):
            ui = self.ui = Terminal(Redactor(), plain=True)
            ui.editor = object()
            agent = self.agent()
            agent.client.config.uses_responses = True
            def request(*args, on_text, on_tool, **kwargs):
                on_text("provisional")
                on_tool({"index": 0, "id": "call", "name": "read_file", "arguments": "{}"})
                raise exception
            agent.client.complete = request
            with self.assertRaises(type(exception)):
                agent.run("work")
            shown = "".join(t for _, t in ui.fragments())
            self.assertIn("provisional", shown)
            self.assertIn("已中断（已保留输出，未写入会话）", shown)
            self.assertFalse(ui.streaming)
            self.assertNotIn("provisional", str(self.session.messages))
            self.tools.execute.assert_not_called()

    def test_interrupted_stream_preserves_text_without_flushing_partial_secret(self):
        from miniagent.ui import Terminal
        redactor = Redactor()
        redactor.add("sk-secret-token-12345")
        ui = self.ui = Terminal(redactor, plain=True)
        ui.editor = object()
        agent = self.agent()
        agent.client.config.uses_responses = True
        def request(*args, on_text, **kwargs):
            on_text("visible reply ")
            on_text("sk-secret")
            raise APIError("API request timed out; try again or increase --timeout")
        agent.client.complete = request
        with self.assertRaises(APIError):
            agent.run("work")
        shown = "".join(t for _, t in ui.fragments())
        self.assertIn("visible reply", shown)
        self.assertNotIn("sk-secret", shown)
        self.assertIn("已中断（已保留输出，未写入会话）", shown)

    def test_native_pending_job_blocks_preview_and_validated_final(self):
        from miniagent.ui import Terminal
        ui = self.ui = Terminal(Redactor(), plain=True)
        ui.editor = object()
        agent = self.agent(completion("premature"), completion("verified"))
        agent.client.config.uses_responses = True
        agent._completion_blockers = Mock(side_effect=[[{'id': 1}], [{'id': 1}], [], []])
        original = agent.client.complete
        def request(*args, on_text, **kwargs):
            if not agent.client.requests:
                self.assertIsNone(on_text)
            return original(*args, on_text=on_text, **kwargs)
        agent.client.complete = request
        self.assertTrue(agent.run("work"))
        shown = "".join(t for _, t in ui.fragments())
        self.assertNotIn("premature", shown)
        self.assertEqual(shown.count("verified"), 1)

    def test_context_statistics_include_fixed_messages_and_tools(self):
        agent = self.agent(context_tokens=256000)
        agent.fixed = [{'role': 'system', 'content': 'fixed instructions'}]
        self.tools.schemas = [{'type': 'function', 'function': {'name': 'example_tool'}}]
        self.session.append({'role': 'user', 'content': 'current input'})
        self.assertEqual(agent.context_usage(),
                         (estimate_tokens([*agent.request_messages(), self.tools.schemas]), 256000))

    def test_context_and_request_counts_survive_resume(self):
        from miniagent.ui import Terminal
        reply = completion("done")
        reply["usage"] = dict(input_tokens=800, output_tokens=90,
                              output_tokens_details={"reasoning_tokens": 40},
                              input_tokens_details={"cached_tokens": 500})
        self.tools.schemas = [{"name": "read"}]
        agent = self.agent(reply)
        self.assertTrue(agent.run("work"))
        self.assertEqual(agent.context_usage()[0], 850)
        restored = Session(self.workspace, "deepseek", "fake-model", save=False).load("latest")
        ui = Terminal(Redactor(), plain=True)
        ui.restore(restored.messages, restored.data)
        shown = "".join(t for _, t in ui.fragments())
        self.assertIn("本次请求用量 · 输入 800（缓存 500） · 输出 90（推理 40）", shown)
        resumed = Agent(agent.client, restored, self.tools, [], ui)
        self.assertEqual(resumed.context_usage()[0], 850)
        self.assertNotIn("message_usage", json.dumps(resumed.request_messages()))
        restored.append({"role": "user", "content": "next"})
        self.assertGreater(resumed.context_usage()[0], 850)

    def test_round_limit_preserves_request_prefix(self):
        replies = [completion(None, [call(str(i))]) for i in range(8)]
        agent = self.agent(*replies, completion(), max_rounds=9)
        self.assertTrue(agent.run("work"))
        requests = [r["messages"] for r in agent.client.requests]
        self.assertEqual(len(requests), 9)
        self.assertEqual(requests[0][-1]["content"], "work")
        for previous, current in zip(requests, requests[1:]):
            self.assertEqual(current[:-2], previous)
            self.assertEqual([m["role"] for m in current[-2:]], ["assistant", "tool"])

    def test_output_limit_continuation_reduces_size_without_replaying_calls(self):
        from miniagent.transport import OutputLimitError
        agent = self.agent(completion(None, [call("one")]), OutputLimitError(), completion())
        self.assertTrue(agent.run("work"))
        self.tools.execute.assert_called_once()
        self.assertIn("Split large edits", agent.client.requests[-1]["messages"][-1]["content"])
        self.ui.discard_tool_stream.assert_any_call(interrupted=True)
        self.assertNotIn("last_failure", self.session.data)

    def test_output_limit_retry_is_once_per_run_and_respects_round_limit(self):
        from miniagent.transport import OutputLimitError
        for rounds in (1, 4):
            with self.subTest(rounds=rounds):
                replies = [OutputLimitError()]
                if rounds > 1:
                    replies.extend([completion(None, [call("one")]), OutputLimitError()])
                agent = self.agent(*replies, completion(), max_rounds=rounds)
                with self.assertRaises(OutputLimitError):
                    agent.run("work")
                self.assertEqual(len(agent.client.requests), len(replies))
                self.assertEqual(self.session.data["last_failure"]["error_type"], "OutputLimitError")
                self.assertTrue(agent.run())
        self.tools.execute.assert_called_once()

    def test_usage_is_shown_once_after_each_reply_and_its_tool_results(self):
        response = completion('working', [call('a'), call('b')])
        response['usage'] = {'prompt_tokens': 100, 'completion_tokens': 20}
        agent = self.agent(response, completion('done'))
        observed = []
        self.ui.end_stream.side_effect = lambda: observed.append('reply')
        self.ui.usage.side_effect = lambda usage: observed.append(('usage', usage))
        self.ui.result.side_effect = lambda result, **kwargs: observed.append('result')
        agent.run('work')
        self.assertEqual(observed, ['reply', 'result', 'result', ('usage', response['usage']),
                                    'reply', ('usage', {})])

    def test_usage_is_shown_when_tool_execution_is_interrupted(self):
        response = completion(None, [call('a')])
        response['usage'] = {'prompt_tokens': 100, 'completion_tokens': 20}
        self.tools.execute.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.agent(response).run('work')
        self.ui.usage.assert_called_once_with(response['usage'])

    def test_final_text_reaches_ui_while_request_is_still_streaming(self):
        agent = self.agent()

        def complete(messages, tools=None, on_text=None, on_tool=None, on_summary=None, on_reasoning=None, on_thinking=None):
            for part in ('[final', '_answer]', '\n', 'hello', ' world'):
                on_text(part)
                if part == 'hello':
                    self.assertIn('hello', [entry.args[0] for entry in self.ui.stream.call_args_list])
            return completion('hello world')
        agent.client.complete = complete
        self.assertTrue(agent.run('work'))
        self.assertEqual(''.join(entry.args[0] for entry in self.ui.stream.call_args_list), 'hello world')
        self.ui.work_summary.assert_called_once()

    def test_tool_stream_preview_is_discarded_before_normal_tool_display(self):
        agent = self.agent(completion(None, [call('a', '{"value":1}')]), completion('done'))
        original = agent.client.complete

        def complete(messages, tools=None, on_text=None, on_tool=None, on_summary=None, on_reasoning=None, on_thinking=None):
            on_tool({'index': 0, 'id': 'a', 'name': 'example_tool',
                     'arguments': '{"value":1}'})
            return original(messages, tools=tools, on_text=on_text, on_tool=on_tool)

        agent.client.complete = complete
        self.assertTrue(agent.run('work'))
        self.ui.tool_stream.assert_any_call({
            'index': 0, 'id': 'a', 'name': 'example_tool', 'arguments': '{"value":1}'})
        names = [entry[0] for entry in self.ui.mock_calls]
        self.assertLess(names.index('discard_tool_stream'), names.index('tool'))

    def test_failed_stream_discards_tool_preview_before_repair(self):
        agent = self.agent()

        def complete(messages, tools=None, on_text=None, on_tool=None, on_summary=None, on_reasoning=None, on_thinking=None):
            on_tool({'index': 0, 'id': 'a', 'name': 'example_tool',
                     'arguments': '{"value":1}'})
            raise APIError('stream ended before DONE')

        agent.client.complete = complete
        with self.assertRaises(APIError):
            agent.run('work')
        names = [entry[0] for entry in self.ui.mock_calls]
        self.assertLess(names.index('discard_tool_stream'), names.index('end_stream'))
        self.assertEqual(self.session.data['status'], 'interrupted')

    def test_initial_model_failure_is_saved_and_cleared_on_success(self):
        for kind in (ValueError, OSError, APIError):
            with self.subTest(kind=kind), self.assertRaises(kind):
                self.agent(kind('bad test-secret-key')).run('work')
            data = read_checkpoint(self.session.path)
            self.assertEqual(data['status'], 'interrupted')
            failure = data['last_failure']
            self.assertEqual(failure['stage'], 'model_request')
            self.assertEqual(failure['error_type'], kind.__name__)
            self.assertEqual((failure['provider'], failure['model']), ('deepseek', 'fake-model'))
            self.assertNotIn('test-secret-key', failure['error'])
        self.agent(completion()).run('next')
        self.assertNotIn('last_failure', read_checkpoint(self.session.path))

    def test_stream_error_diagnostics_omit_provider_body_and_limit_events(self):
        raw = (b'data: {"choices":[{"delta":{"content":"private","private-key":"private"}}]}\n\n' * 7
               + b'data: {"error":{"message":"private test-secret-key"}}\n\n')
        for enabled in (False, True):
            agent = self.agent(phase_diagnostics=enabled)
            client = ChatClient(Config(api_mode='chat', model='deepseek-chat', max_retries=0), 'test-secret-key')
            response = io.BytesIO(raw)
            response.headers = {'x-request-id': 'req-123'}
            response.status = 200
            client._opener = Mock(open=Mock(return_value=response))
            agent.client = client
            with self.assertRaises(APIError):
                agent.run('work')
            data = read_checkpoint(self.session.path)
            failure = data['last_failure']
            self.assertNotIn('private', json.dumps(failure))
            self.assertNotIn('test-secret-key', json.dumps(failure))
            self.assertEqual((failure['http_status'], failure['request_id']), (200, 'req-123'))
            self.assertEqual(failure['stream']['event_count'], 8)
            self.assertFalse(failure['stream']['received_done'])
            self.assertEqual(len(failure['stream'].get('recent', [])), 5 if enabled else 0)
            self.tools.execute.assert_not_called()

    def test_tool_finish_with_null_trailer_executes_once(self):
        agent = self.agent()
        client = ChatClient(Config(api_mode='chat', model='deepseek-chat', max_retries=0), 'test-secret-key')
        def event(delta, finish=None):
            return ('data: ' + json.dumps({'choices': [{'delta': delta, 'finish_reason': finish}]}) + '\n\n').encode()
        done = b'data: [DONE]\n\n'
        first = (event({'tool_calls': [dict(call('once'), index=0)]}, 'tool_calls')
                 + event({}, 'tool_calls') + event({'tool_calls': None, 'role': None}) + done)
        second = event({'content': '[final_answer]\ndone'}, 'stop') + done
        client._opener = Mock(open=Mock(side_effect=[io.BytesIO(first), io.BytesIO(second)]))
        agent.client = client
        self.assertTrue(agent.run('work'))
        self.tools.execute.assert_called_once()
        self.assertEqual([m['role'] for m in self.session.messages], ['user', 'assistant', 'tool', 'assistant'])

    def test_interrupted_request_still_gets_work_summary(self):
        agent = self.agent(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            agent.run('work')
        self.ui.work_summary.assert_called_once()
        self.assertNotIn("last_failure", read_checkpoint(self.session.path))

    def test_multiple_tools_are_checkpointed_before_action_then_all_observed(self):
        ids_seen_on_disk = []

        def execute(name, arguments):
            checkpoint = read_checkpoint(self.session.path)
            ids_seen_on_disk.append([item["id"] for item in checkpoint["messages"][1]["tool_calls"]])
            if len(ids_seen_on_disk) == 2:
                self.assertEqual(checkpoint["messages"][-1]["tool_call_id"], "a")
            return {"ok": True, "value": arguments["value"]}

        self.tools.execute.side_effect = execute
        agent = self.agent(completion(None, [call("a", '{"value":1}'), call("b", '{"value":2}')]), completion("verified"))
        self.assertTrue(agent.run("do both"))
        self.assertEqual(ids_seen_on_disk, [["a", "b"], ["a", "b"]])
        next_messages = agent.client.requests[1]["messages"]
        self.assertEqual([item["tool_call_id"] for item in next_messages if item["role"] == "tool"], ["a", "b"])
        self.assertEqual(self.session.data["status"], "complete")

    def test_interrupt_repairs_current_and_remaining_calls_and_resume_does_not_replay(self):
        actions = []

        def execute(name, arguments):
            actions.append(arguments["value"])
            if len(actions) == 2:
                (self.workspace / "effect.txt").write_text("action happened before interruption", encoding="utf-8")
                raise KeyboardInterrupt()
            return {"ok": True}

        self.tools.execute.side_effect = execute
        agent = self.agent(completion(None, [call("a", '{"value":1}'), call("b", '{"value":2}'), call("c", '{"value":3}')]))
        with self.assertRaises(KeyboardInterrupt):
            agent.run("run tools")
        self.assertEqual(actions, [1, 2])
        results = [json.loads(item["content"]) for item in self.session.messages if item["role"] == "tool"]
        self.assertTrue(results[0]["ok"])
        self.assertTrue(results[1]["interrupted"])
        self.assertTrue(results[2]["interrupted"])
        self.session.close()
        restored = Session(self.workspace, "deepseek", "fake-model").load(self.session.data["id"])
        self.addCleanup(restored.close)
        agent.session = restored
        agent.client = ScriptedClient([completion("Inspect effect.txt before deciding what to do next")])
        self.assertTrue(agent.can_continue)
        expected = agent.request_messages()
        self.assertTrue(agent.run())
        self.assertEqual(agent.client.requests[0]["messages"], expected)
        self.assertEqual(actions, [1, 2])
        self.assertTrue((self.workspace / "effect.txt").exists())
        self.assertEqual(validate_and_repair(restored.messages), restored.messages)

    def test_bad_arguments_produce_tool_results_and_model_can_correct_them(self):
        agent = self.agent(
            completion(None, [call("a", "{"), call("b", "[]")]),
            completion(None, [call("c", '{"value":3}')]), completion("done"))
        self.assertTrue(agent.run("try tools"))
        first_results = [json.loads(item["content"]) for item in agent.client.requests[1]["messages"] if item["role"] == "tool"]
        self.assertEqual(len(first_results), 2)
        self.assertTrue(all(result["ok"] is False for result in first_results))
        self.tools.execute.assert_called_once_with("example_tool", {"value": 3})

    def test_real_tool_results_feed_next_request_and_persist_with_error_codes(self):
        (self.workspace / "code.py").write_text("needle\n", encoding="utf-8")
        manager = ProcessManager(self.workspace, lambda *args: True, lambda text: text)
        self.addCleanup(manager.close)
        self.tools = ToolRegistry(self.workspace, manager, lambda *args: False, lambda text: text)
        agent = self.agent(completion(None, [
            call("search", json.dumps({"query": "needle", "files_only": True}), "search_text"),
            call("denied", json.dumps({"path": "new.py", "content": "new"}), "write_file"),
            # This test asserts a terminal observation in the next request.
            # Do not ask a slow-starting shell to yield an intermediate job.
            call("command", json.dumps({"command": "echo finished", "max_output_bytes": 256}), "run_command"),
        ]), completion("done"))
        self.assertTrue(agent.run("inspect and verify"))
        outputs = {m["tool_call_id"]: parse_observation(m["content"]) for m in agent.client.requests[1]["messages"] if m["role"] == "tool"}
        self.assertEqual(outputs["search"][1], "code.py")
        self.assertEqual(outputs["denied"][0]["error_code"], "APPROVAL_DENIED")
        self.assertTrue(outputs["command"][0]["complete"])
        self.assertEqual(outputs["command"][0]["exit_code"], 0)
        self.assertFalse((self.workspace / "new.py").exists())
        restored = Session(self.workspace, "deepseek", "fake-model", save=False).load(self.session.data["id"])
        self.assertEqual(restored.messages, self.session.messages)

    def test_partial_api_error_never_executes_tools_and_leaves_resumable_history(self):
        agent = self.agent(APIError("stream ended before DONE"))
        with self.assertRaises(APIError):
            agent.run("do something")
        self.tools.execute.assert_not_called()
        self.assertEqual(self.session.data["status"], "interrupted")
        self.assertEqual(self.session.messages, [{"role": "user", "content": "do something"}])

    def test_duplicate_call_ids_rejected_without_action(self):
        agent = self.agent(completion(None, [call("same"), call("same")]))
        with self.assertRaisesRegex(APIError, "Duplicate"):
            agent.run("do something")
        self.tools.execute.assert_not_called()
        self.assertEqual(len(self.session.messages), 1)

    def test_round_limit_leaves_complete_tool_pairs(self):
        agent = self.agent(completion(None, [call("a"), call("b")]), max_rounds=1)
        self.assertFalse(agent.run("keep working"))
        self.assertEqual(self.session.data["status"], "limit")
        self.assertEqual(validate_and_repair(self.session.messages), self.session.messages)
        self.assertEqual(len(self.session.messages), 4)

    def compaction_history(self):
        return [
            {"role": "user", "content": "old goal"},
            completion(None, [call("old")])["choices"][0]["message"],
            {"role": "tool", "tool_call_id": "old", "content": '{"ok":true}'},
            {"role": "assistant", "content": "old result"},
            {"role": "user", "content": "current goal"},
            completion(None, [call("a"), call("b")])["choices"][0]["message"],
            {"role": "tool", "tool_call_id": "a", "content": '{"ok":true}'},
            {"role": "tool", "tool_call_id": "b", "content": '{"ok":true}'},
            {"role": "assistant", "content": "both done"},
            {"role": "user", "content": "follow up"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "continue"},
        ]

    def test_compaction_keeps_archive_and_retains_tool_pairs_at_boundary(self):
        self.session.data["messages"] = self.compaction_history()
        archive = copy.deepcopy(self.session.messages)
        summary = "Goal: current goal\nConstraints: test-secret-key\nCompleted work: old result\nImportant findings: files\nNext steps: continue"
        agent = self.agent(completion(summary), context_chars=3000)
        self.assertTrue(agent.compact(force=True))
        self.assertEqual(self.session.data["context_start"], 5)
        self.assertEqual(self.session.messages, archive)
        active = self.session.active_messages()
        self.assertEqual(validate_and_repair(active), active)
        self.assertNotIn("test-secret-key", json.dumps(active))
        self.assertEqual(json.loads(self.session.path.read_text(encoding="utf-8"))["messages"], archive)
        self.assertIsNone(agent.client.requests[0]["tools"])
        self.assertFalse(agent.client.requests[0]["stream"])

    def test_failed_compaction_preserves_memory_and_archive(self):
        self.session.data["messages"] = self.compaction_history()
        previous = copy.deepcopy(self.session.data)
        agent = self.agent(completion("x" * 16_001))
        self.assertTrue(agent.compact(force=True))
        self.assertTrue(self.session.data["context_failure"])
        self.assertEqual(self.session.messages, previous["messages"])

    def test_old_large_results_keep_stable_previews_after_restore_and_continue(self):
        result = {"ok": True, "content": "x" * 8000, "total_lines": 1}
        self.session.append({"role": "user", "content": "original task"})
        self.session.append(completion(None, [call("large", '{"path":"x"}', "read_file")])["choices"][0]["message"])
        self.session.append({"role": "tool", "tool_call_id": "large", "content": json.dumps(result)})
        for index in range(6):
            self.session.append({"role": "user", "content": f"note {index}"})
        self.session.data["status"] = "limit"
        agent = self.agent(context_chars=4000)
        self.assertFalse(agent.compact())
        self.assertEqual(agent.client.requests, [])
        prefix = agent.request_messages()
        self.assertEqual(json.loads(prefix[2]["content"])["result_ref"], "large")
        projected = model_observation({"content": json.dumps(result)}, "read_file")["content"]
        self.assertEqual(agent.tool_statistics()["large"]["result"], estimate_tokens(projected))
        self.assertEqual(json.loads(self.session.messages[2]["content"]), result)
        identifier = self.session.data["id"]
        self.session.close()
        with ProcessManager(self.workspace, self.ui.approve, self.session.redact) as manager:
            self.session = Session(self.workspace, "deepseek", "fake-model", save=False).load(identifier)
            self.tools = ToolRegistry(self.workspace, manager, self.ui.approve, self.session.redact)
            # Restore with the real tool catalog instead of the empty stub above.
            catalog_chars = len(json.dumps(self.tools.schemas, ensure_ascii=False))
            agent = self.agent(completion(), context_chars=catalog_chars + 12_000)
            self.assertEqual(agent.request_messages(), prefix)
            self.assertTrue(agent.run())
            self.assertEqual(agent.client.requests[0]["messages"], prefix)
            self.assertEqual(validate_and_repair(agent.client.requests[0]["messages"]), prefix)
            archived = self.tools.execute("read_tool_result", {"tool_call_id": "large", "limit": 24_000})
            self.assertEqual(json.loads(archived["content"]), result)

    def test_multi_search_groups_overlapping_context_for_the_model(self):
        (self.workspace / "sample.py").write_text("before\nneedle NEST\nshared\nnest\nend\n", encoding="utf-8")
        with ProcessManager(self.workspace, self.ui.approve, self.session.redact) as manager:
            self.tools = ToolRegistry(self.workspace, manager, self.ui.approve, self.session.redact)
            search = call("multi", json.dumps({"queries": ["needle", "nest", "NEEDLE"],
                                                "case_sensitive": False, "context_lines": 2}), "search_text")
            agent = self.agent(completion(None, [search]), completion())
            self.assertTrue(agent.run("search"))
        meta, body = parse_observation(agent.client.requests[-1]["messages"][-1]["content"])
        self.assertEqual(meta, {"ok": True})
        self.assertEqual(body, "sample.py\n1- before\n2: needle NEST\n3- shared\n4: nest\n5- end")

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

    def test_sudo_notice_does_not_mutate_schemas_and_uses_tail_message(self):
        from types import SimpleNamespace
        with ProcessManager(self.workspace, self.ui.approve, self.session.redact) as manager:
            self.tools = ToolRegistry(self.workspace, manager, self.ui.approve, self.session.redact)
            before_schemas = copy.deepcopy(self.tools.schemas)
            manager.sudo = SimpleNamespace(label="sudo 30:00", once=False, revoke=lambda: None)
            self.assertEqual(self.tools.schemas, before_schemas)
            agent = self.agent(completion())
            self.assertTrue(agent.run("check root"))
            last_msg = agent.client.requests[0]["messages"][-1]
            self.assertEqual(last_msg["role"], "user")
            self.assertIn("/sudo active", last_msg["content"])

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


if __name__ == "__main__":
    unittest.main()
