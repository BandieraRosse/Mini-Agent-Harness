"""Turn completion with optional phases and required job observations."""

import copy
import json
from pathlib import Path
import tempfile
import threading
import unittest
from tests.storage_case import StorageCase
from unittest.mock import Mock, patch

from miniagent.api import APIError
from miniagent.budget import parse_observation
from miniagent.core import Agent
from miniagent.messages import MessageDisplay, classify
from miniagent.processes import ProcessManager
from miniagent.sessions import Session, validate_and_repair
from miniagent.tools import ToolRegistry
from tests.test_core import ScriptedClient, call, completion
from tests.process_fixtures import STARTUP_TIMEOUT, python_commands


class TurnLifecycleTests(StorageCase):
    def setUp(self):
        super().setUp()
        self.python_command = python_commands(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.manager = ProcessManager(self.root, lambda *args: True, lambda value: value)
        self.addCleanup(self.manager.close)
        self.tools = ToolRegistry(self.root, self.manager, lambda *args: True, lambda value: value)
        self.session = Session(self.root, "custom", "fake", save=False)
        self.ui = Mock(take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))

    def agent(self, *responses, **kwargs):
        return Agent(ScriptedClient(responses), self.session, self.tools, [], self.ui, **kwargs)

    def test_synthetic_edit_trace_and_turn_changes(self):
        from scripts.analyze_tool_traces import analyze
        path = Path(__file__).parent / "fixtures" / "tool_traces" / "patch_empty_id.json"
        trace = json.loads(path.read_text(encoding="utf-8"))
        legacy_report = analyze([trace])
        self.assertEqual(legacy_report["recovery_rate"], 1)
        self.assertEqual(legacy_report["syntax_errors"], 1)
        self.assertEqual(legacy_report["first_success_rate"], 0)
        target = self.root / "ui.py"
        target.write_bytes(b"old\n")
        responses = [
            completion(None, [call("call_0", json.dumps({"path": "ui.py", "edits": [{"old_text": "stale", "new_text": "new"}]}), "edit_file")]),
            completion(None, [call("call_1", json.dumps({"path": "ui.py", "edits": [{"old_text": "old", "new_text": "new"}]}), "edit_file")]),
        ]
        agent = self.agent(*responses, completion(), completion())
        self.assertTrue(agent.run("Update ui.py"))
        self.assertEqual(target.read_bytes(), b"new\n")
        report = analyze([self.session.data])
        self.assertEqual(report["recovery_rate"], 1)
        self.assertEqual(report["mismatches"], 1)
        self.assertEqual(report["first_success_rate"], 0)
        sent = agent.client.requests[1]["messages"]
        first = json.loads(next(m["content"] for m in sent if m["role"] == "tool"))
        self.assertEqual(first["error_code"], "EDIT_CONFLICT")
        change, = self.tools.changes.records
        self.assertEqual((change.tool, change.path, change.status), ("edit_file", "ui.py", "applied"))
        self.assertNotEqual(change.before_hash, change.after_hash)

        def read(path):
            return (self.root / path).read_bytes()

        self.assertEqual(self.tools.changes.needs_review(read), [])
        target.write_bytes(b"user\n")
        self.assertEqual(self.tools.changes.needs_review(read), ["ui.py"])
        self.assertTrue(agent.run("next task"))
        self.assertEqual(self.tools.changes.records, [])

    def test_unlimited_default_rounds_and_no_exploration_interruption(self):
        (self.root / 'sample').write_text('test', encoding='utf-8')
        reads = [completion(None, [call(f'r{i}', '{"path":"sample"}', 'read_file')]) for i in range(45)]
        agent = self.agent(*reads, completion('all clear'))
        self.assertTrue(agent.run('deep inspection'))
        self.assertEqual(len(agent.client.requests), 46)
        self.assertFalse(any('runtime_notice' in m for m in self.session.messages))
        self.assertEqual(self.session.data['active_turn']['rounds'], 46)
        self.assertEqual(validate_and_repair(self.session.messages), self.session.messages)

    def test_round_numbers_increment_across_continue_without_reaching_model(self):
        from miniagent.ui import Terminal
        from miniagent.security import Redactor
        self.ui = Terminal(Redactor(), plain=True)
        (self.root / 'sample').write_text('test', encoding='utf-8')
        r1 = completion(None, [call('c1', '{"path":"sample"}', 'read_file')])
        r2 = completion(None, [call('c2', '{"path":"sample"}', 'read_file')])
        r3 = completion('finished')
        for resp in (r1, r2, r3):
            resp['usage'] = {'prompt_tokens': 50, 'completion_tokens': 10}
        agent = self.agent(r1, r2, r3, max_rounds=2)
        self.assertFalse(agent.run('multi-step'))
        self.assertEqual(self.session.data['active_turn']['rounds'], 2)
        self.assertTrue(agent.run())
        self.assertEqual(self.session.data['active_turn']['rounds'], 3)
        shown = ''.join(part for _, part in self.ui.fragments())
        self.assertIn('第 1 轮 · 本次请求用量', shown)
        self.assertIn('第 2 轮 · 本次请求用量', shown)
        self.assertIn('第 3 轮 · 本次请求用量', shown)
        self.assertNotIn('任务累计', self.ui.statistics())
        self.assertIsNotNone(self.ui.task_elapsed_seconds())
        sent = json.dumps(agent.client.requests, ensure_ascii=False)
        self.assertNotIn('第 1 轮', sent)
        self.assertNotIn('第 2 轮', sent)
        self.assertNotIn('第 3 轮', sent)
        restored_ui = Terminal(Redactor(), plain=True)
        restored_ui.restore(self.session.messages, self.session.data)
        restored_text = ''.join(part for _, part in restored_ui.fragments())
        self.assertIn('第 1 轮 · 本次请求用量', restored_text)
        self.assertIn('第 3 轮 · 本次请求用量', restored_text)

    def test_repeat_statistics_only_count_matching_successful_observations(self):
        (self.root / "sample").write_text("hello", encoding="utf-8")
        calls = [
            call("a", '{"path":"sample"}', "read_file"),
            call("b", '{"path":"sample","limit":10}', "read_file"),
            call("c", '{"path":"sample","query":"hello"}', "search_text"),
            call("d", '{"query":"hello","path":"sample"}', "search_text"),
            call("e", '{"query":"hell","path":"sample"}', "search_text"),
            call("f", '{"path":"missing"}', "read_file"),
            call("g", '{"path":"missing"}', "read_file"),
        ]
        agent = self.agent(completion(None, calls), completion(), completion(None, [
            call("changed", '{"path":"sample"}', "read_file")]), completion())
        self.assertTrue(agent.run("read twice"))
        (self.root / "sample").write_text("updated", encoding="utf-8")
        self.assertTrue(agent.run("read again"))
        with patch.object(self.tools, "execute", side_effect=AssertionError):
            stats = agent.tool_statistics()
        self.assertEqual({key for key, row in stats.items() if row.get("repeat")}, {"b", "d"})
        self.assertEqual(stats["g"]["outcome"], "failed")
        self.assertNotIn("turn_usage", json.dumps(agent.client.requests))

    def test_text_only_commentary_continues_until_explicit_final(self):
        progress = completion("[commentary]\nChecking the repository")
        progress["choices"][0]["message"].pop("phase")
        agent = self.agent(progress, completion(None, [call("read", '{"path":"."}', "list_directory")]), completion("Finished"))
        self.assertTrue(agent.run("inspect"))
        self.assertEqual(len(agent.client.requests), 3)
        self.assertEqual(self.session.messages[1]["phase"], "commentary")
        shown = "".join(c.args[0] for c in self.ui.stream.call_args_list)
        self.assertEqual(shown, "Checking the repositoryFinished")
        self.assertNotIn("[commentary]", shown)

    def test_followups_during_request_reach_next_request_after_complete_tool_group(self):
        for first in (completion('First answer'),
                      completion(None, [call('read', '{"path":"."}', 'list_directory')])):
            with self.subTest(tool_calls=bool(first['choices'][0]['message'].get('tool_calls'))):
                self.session = Session(self.root, 'openai', 'fake', save=False)
                pending = []
                def take():
                    result = pending[:]
                    pending.clear()
                    return result
                self.ui.take_pending_inputs.side_effect = take
                agent = self.agent(first, completion('Updated answer'))
                complete = agent.client.complete
                def request(*args, **kwargs):
                    response = complete(*args, **kwargs)
                    if len(agent.client.requests) == 1:
                        pending.extend(['补充要求一', '补充要求二'])
                    return response
                agent.client.complete = request
                self.assertTrue(agent.run('work'))
                self.assertEqual(len(agent.client.requests), 2)
                messages = agent.client.requests[1]['messages']
                self.assertEqual([m['content'] for m in messages[-2:]], ['补充要求一', '补充要求二'])
                self.assertEqual(validate_and_repair(messages), messages)
                self.assertFalse(pending)
                self.assertEqual(self.session.data["turn_usage"]["0"]["requests"], 2)

    def test_untagged_answer_completes_once_without_inventing_a_phase(self):
        for native in (False, True):
            with self.subTest(responses=native):
                self.session = Session(self.root, 'openai', 'fake', save=False)
                self.ui.reset_mock()
                reply = completion("你好")
                reply["choices"][0]["message"].pop("phase")
                agent = self.agent(reply, max_rounds=1)
                agent.client.config.uses_responses = native
                self.assertTrue(agent.run("介绍你自己"))
                self.assertEqual(len(agent.client.requests), 1)
                self.assertEqual(self.session.data["status"], "complete")
                self.assertEqual(len(self.session.messages), 2)
                self.assertEqual(self.session.messages[-1], {"role": "assistant", "content": "你好"})
                self.ui.stream.assert_called_once_with("你好")

    def test_empty_or_incomplete_reply_cannot_end_turn(self):
        for body, reason in ((None, "stop"), ("  ", "stop"), ("partial", "length"),
                             ("missing call", "tool_calls"), ("[final_answer]", "stop")):
            with self.subTest(body=body):
                self.session = Session(self.root, 'openai', 'fake', save=False)
                reply = completion(body)
                reply["choices"][0]["message"].pop("phase")
                reply["choices"][0]["finish_reason"] = reason
                with self.assertRaises(APIError):
                    self.agent(reply).run("work")
                self.assertEqual(self.session.data["status"], "interrupted")
                self.assertEqual(self.session.messages[-1]["role"], "user")

    def test_end_turn_false_continues_then_untagged_answer_finishes(self):
        progress, answer = completion("Checking"), completion("Done")
        for reply in (progress, answer):
            reply["choices"][0]["message"].pop("phase")
        progress["choices"][0]["end_turn"] = False
        agent = self.agent(progress, answer)
        self.assertTrue(agent.run("work"))
        self.assertEqual(len(agent.client.requests), 2)
        self.assertEqual(self.session.messages[1]["phase"], "commentary")
        self.assertNotIn("phase", self.session.messages[-1])

    def test_phase_diagnostics_show_missing_without_saving_metadata(self):
        draft = completion('private answer')
        draft['choices'][0]['message'].pop('phase')
        draft['phase_diagnostic'] = {'transport': 'chat/sse', 'fields': ['delta.end_turn']}
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.session = Session(self.root, 'openai', 'fake', save=False)
                self.ui.reset_mock()
                agent = self.agent(draft, phase_diagnostics=enabled)
                self.assertTrue(agent.run('answer'))
                notices = [entry.args[0] for entry in self.ui.notice.call_args_list]
                traces = [json.loads(text.split('：', 1)[1]) for text in notices if text.startswith('阶段诊断：')]
                if enabled:
                    self.assertEqual([(t['round'], t['stage'], t['phase']) for t in traces],
                                     [(1, 'reply', 'missing')])
                    self.assertEqual(traces[0]['fields'], ['delta.end_turn'])
                    self.assertNotIn('private answer', repr(traces))
                else:
                    self.assertEqual(traces, [])
                self.assertTrue(all(r.get('phase_diagnostics', False) == enabled for r in agent.client.requests))
                self.assertFalse(any('phase_diagnostic' in m for m in self.session.messages))

    def test_followup_during_untagged_reply_goes_directly_to_next_request(self):
        draft = completion('C and Vulkan project advice')
        draft['choices'][0]['message'].pop('phase')
        agent = self.agent(draft, completion('[final_answer] Windows and PowerShell advice'))
        self.ui.take_pending_inputs.side_effect = [[], ['面向 Windows，用 PowerShell'], [], []]
        self.assertTrue(agent.run('大型 C 和 Vulkan 项目'))
        self.assertEqual(len(agent.client.requests), 2)
        prior, followup = agent.client.requests[1]['messages'][-2:]
        self.assertEqual(prior['content'], 'C and Vulkan project advice')
        self.assertNotIn('phase_missing', prior)
        self.assertEqual(followup, {'role': 'user', 'content': '面向 Windows，用 PowerShell'})
        self.assertEqual([entry.args[0] for entry in self.ui.stream.call_args_list],
                         ['C and Vulkan project advice', 'Windows and PowerShell advice'])

    def test_untagged_replies_wait_for_required_job_result(self):
        job = self.manager.run(self.python_command("raise SystemExit(3)"), yield_time_ms=0)
        self.assertTrue(self.manager._jobs[job["job_id"]].done.wait(STARTUP_TIMEOUT))
        draft = completion('The required job still needs checking')
        draft['choices'][0]['message'].pop('phase')
        poll = call("poll", json.dumps({"job_id": job["job_id"]}), "poll_command")
        agent = self.agent(draft, draft, completion(None, [poll]), completion('Verification failed'))
        self.assertTrue(agent.run('verify'))
        for request in agent.client.requests[1:3]:
            reminder = request['messages'][-1]['content']
            self.assertIn('Required job results must be observed', reminder)
            self.assertIn(job['job_id'], reminder)
        self.assertTrue(self.session.messages[1]['completion_deferred'])
        self.ui.stream.assert_called_once_with('Verification failed')
        tool_result = agent.client.requests[-1]['messages'][-1]
        self.assertEqual(tool_result['tool_call_id'], 'poll')
        self.assertEqual(json.loads(tool_result['content'])['exit_code'], 3)

    def test_untagged_tool_text_is_admitted_without_replaying_tools(self):
        response = completion('Checking', [call('read', '{"path":"."}', 'list_directory')])
        response['choices'][0]['message'].pop('phase')
        self.assertTrue(self.agent(response, completion('Done')).run('inspect'))
        self.assertEqual(sum(m['role'] == 'tool' for m in self.session.messages), 1)
        self.assertEqual(''.join(c.args[0] for c in self.ui.stream.call_args_list), 'CheckingDone')

    def test_finished_but_unobserved_job_blocks_final_until_poll(self):
        job = self.manager.run(self.python_command("raise SystemExit(3)"), yield_time_ms=0)
        self.assertTrue(self.manager._jobs[job["job_id"]].done.wait(STARTUP_TIMEOUT))
        poll = call("poll", json.dumps({"job_id": job["job_id"]}), "poll_command")
        agent = self.agent(completion("Premature success"), completion(None, [poll]), completion("Verification failed with exit 3"))
        self.assertTrue(agent.run("verify"))
        shown = "".join(c.args[0] for c in self.ui.stream.call_args_list)
        self.assertNotIn("Premature success", shown)
        self.assertIn("Verification failed", shown)
        observed = json.loads(next(m["content"] for m in self.session.messages if m["role"] == "tool"))
        self.assertEqual(observed["exit_code"], 3)
        self.assertEqual(self.manager.completion_blockers(), [])

    def test_first_command_result_shows_failure_tail_and_keeps_archived_details(self):
        command = self.python_command("print('HEADER');print('x'*20000);print('FAILURE');print('t'*5000);raise SystemExit(3)")
        run = call("run", json.dumps({"command": command}), "run_command")
        agent = self.agent(completion(None, [run]), completion("Verification failed"))
        self.assertTrue(agent.run("verify"))
        self.assertEqual(len(agent.client.requests), 2)
        observed, body = parse_observation(agent.client.requests[1]["messages"][-1]["content"])
        head, sep, tail = (body or "").partition("\n[... omitted ...]\n")
        self.assertTrue(sep)
        self.assertTrue(observed["complete"])
        self.assertEqual(observed["exit_code"], 3)
        self.assertEqual(observed["error_code"], "COMMAND_FAILED")
        self.assertIn("HEADER", head)
        self.assertIn("FAILURE", tail)
        self.assertEqual(len(head.encode()), 6 * 1024)
        self.assertEqual(len(tail.encode()), 18 * 1024)
        self.assertTrue(observed["truncated"])
        self.assertTrue(observed["has_more"])
        self.assertNotIn("cwd", observed)
        self.assertNotIn("elapsed", observed)
        self.assertNotIn("captured_bytes", observed)
        chunks, offset = [], 0
        while True:
            page = self.tools.execute("read_tool_result", {"tool_call_id": "run", "offset": offset, "limit": 24000})
            chunks.append(page["content"])
            if not page.get("truncated"):
                break
            offset = page["next_offset"]
        archived = json.loads("".join(chunks))
        self.assertEqual(archived["job_id"], observed["job_id"])
        self.assertEqual(archived["next_offset"], observed["next_offset"])
        self.assertIn("cwd", archived)
        self.assertIn("captured_bytes", archived)

    def test_live_required_job_blocks_but_explicit_service_does_not(self):
        task = self.manager.run(self.python_command("import time;time.sleep(10)"), yield_time_ms=0)
        agent = self.agent(completion("done"), max_rounds=1)
        self.assertFalse(agent.run("verify"))
        self.assertEqual(self.session.data["status"], "limit")
        self.manager.cancel(task["job_id"])
        self.manager.run(self.python_command("import time;time.sleep(10)"), yield_time_ms=0, purpose="service")
        self.assertTrue(self.agent(completion("Server running during this session")).run("start server"))

    def test_wait_threshold_auto_resumes_and_treats_continue_as_control_input(self):
        command = self.python_command("from pathlib import Path;import time;"
                                 "\nwhile not Path('finish').exists(): time.sleep(.01)\nraise SystemExit(3)")
        launch = call('launch', json.dumps({'command': command, 'yield_time_ms': 0}), 'run_command')
        agent = self.agent(completion(None, [launch]), completion('premature'), completion('original failure'))
        pending = []
        self.ui.has_pending_inputs.side_effect = lambda: bool(pending)

        def notice(message):
            if '退出后会自动继续' in message:
                pending.append('继续')

        def take():
            if pending:
                (self.root / 'finish').touch()
                return [pending.pop()]
            return []

        self.ui.notice.side_effect = notice
        self.ui.take_pending_inputs.side_effect = take
        with patch('miniagent.core.INTERACTIVE_WAIT_MS', 10):
            self.assertTrue(agent.run('verify', interactive=True))
        self.assertEqual(len(agent.client.requests), 3)
        self.assertNotIn('继续', [m.get('content') for m in self.session.messages])
        result = json.loads(agent.client.requests[-1]['messages'][-1]['content'])
        self.assertEqual(result['exit_code'], 3)

    def test_short_commands_after_wait_threshold_return_direct_results(self):
        command = self.python_command("from pathlib import Path; import time\n"
                                 "while not Path('finish').exists(): time.sleep(.01)")
        self.ui.result.side_effect = lambda result, **kwargs: (self.root / 'finish').touch()
        launch = call('launch', json.dumps({'command': command, 'yield_time_ms': 1000}), 'run_command')
        short = call('short', json.dumps({'command': self.python_command("print('done')")}), 'run_command')
        agent = self.agent(completion(None, [launch]), completion(None, [short]), completion('verified'))
        with patch('miniagent.core.INTERACTIVE_WAIT_MS', 10):
            self.assertTrue(agent.run('verify', interactive=True))
        self.assertEqual(len(agent.client.requests), 3)
        results = [m for m in self.session.messages if m['role'] == 'tool']
        self.assertFalse(json.loads(results[0]['content'])['complete'])
        self.assertTrue(results[1]['tool_call_id'].startswith('runtime_'))
        self.assertEqual(results[2]['tool_call_id'], 'short')
        self.assertEqual(json.loads(results[2]['content'])['exit_code'], 0)
        self.assertEqual(len(results), 3)
        self.assertEqual(validate_and_repair(self.session.messages), self.session.messages)

    def test_paused_jobs_survive_a_separate_prompt_and_resume_together(self):
        command = self.python_command("from pathlib import Path;import time;"
                                 "\nwhile not Path('finish').exists(): time.sleep(.01)\nraise SystemExit(3)")
        arguments = json.dumps({'command': command, 'yield_time_ms': 0})
        launches = [call(name, arguments, 'run_command') for name in ('first', 'second')]
        agent = self.agent(completion(None, launches),
                           APIError('disconnect'), completion('separate answer'), completion('original failure'))
        with self.assertRaises(APIError):
            agent.run('verify', interactive=True)
        self.assertTrue(agent.run('separate question', interactive=True))
        self.assertTrue(agent.can_continue)
        (self.root / 'finish').touch()
        self.assertTrue(agent.run(interactive=True))
        observed = [json.loads(result['content']) for result in agent.client.requests[-1]['messages'][-2:]]
        self.assertEqual([result['exit_code'] for result in observed], [3, 3])
        self.assertEqual(len(self.manager._jobs), 2)
        self.assertFalse(agent.can_continue)
        turns = self.session.data["turn_usage"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns["0"]["requests"], 2)
        self.assertEqual(sum(row["requests"] for row in turns.values()), 3)
        self.assertEqual(validate_and_repair(self.session.messages), self.session.messages)

    def test_retry_after_saved_job_results_uses_only_the_model_even_after_reload(self):
        self.session = Session(self.root, 'custom', 'fake')
        self.session.redact.add('session-secret')
        self.addCleanup(self.session.close)
        command = self.python_command("print('one execution')")
        launch = call('launch', json.dumps({'command': command, 'yield_time_ms': 0}), 'run_command')
        failure = APIError('bad session-secret', status=502, request_id='req-1')
        agent = self.agent(completion(None, [launch]), completion('premature'), failure)
        with self.assertRaises(APIError):
            agent.run('verify', interactive=True)
        identifier = self.session.data['id']
        self.session.close()
        self.session = Session(self.root, 'custom', 'fake', save=False).load(identifier)
        self.assertEqual(self.session.data['status'], 'awaiting_model')
        diagnostic = self.session.data['last_failure']
        self.assertEqual((diagnostic['session_id'], diagnostic['stage'], diagnostic['http_status'],
                          diagnostic['request_id']), (identifier, 'model_request', 502, 'req-1'))
        self.assertNotIn('session-secret', diagnostic['error'])
        resumed = self.agent(completion('verified'))
        with patch.object(self.tools, 'execute', wraps=self.tools.execute) as execute:
            self.assertTrue(resumed.run(interactive=True))
            execute.assert_not_called()
        self.assertEqual(resumed.client.requests[0]['messages'], agent.client.requests[-1]['messages'])

    def test_legacy_pending_job_is_reported_unknown_after_restart(self):
        launch = call('launch', '{}', 'run_command')
        self.session.append({'role': 'user', 'content': 'verify'})
        self.session.append(completion(None, [launch])['choices'][0]['message'])
        self.session.append({'role': 'tool', 'tool_call_id': 'launch',
                             'content': '{"job_id":"old","purpose":"task","complete":false}'})
        self.session.data['status'] = 'interrupted'
        agent = self.agent(completion('outcome unknown'))
        self.assertTrue(agent.run(interactive=True))
        result = json.loads(agent.client.requests[0]['messages'][-1]['content'])
        self.assertEqual(result['error_code'], 'UNKNOWN_JOB')
        self.assertEqual(result['job_id'], 'old')
        self.assertEqual(result['job_state'], 'last_seen_running')
        self.assertEqual((result['archive_id'], result['archive_ref']), (3, 'launch'))
        self.assertFalse(result['pollable'])
        self.assertFalse(self.manager.has_jobs)
        self.assertTrue(result['uncertain'])

    def test_followup_wakes_wait_without_stopping_the_process(self):
        started = self.manager.run(self.python_command('import time; time.sleep(10)'), background=True)
        job_id = started['job_id']
        pending = threading.Event()
        ready = threading.Event()
        def take():
            if pending.is_set():
                pending.clear()
                return ['stop that test']
            return []

        def wait_for_followup():
            ready.set()
            return pending.is_set()

        self.ui.take_pending_inputs.side_effect = take
        self.ui.has_pending_inputs.side_effect = wait_for_followup
        poll = call('poll', json.dumps({'job_id': job_id, 'wait_for_completion': True}), 'poll_command')
        cancel = call('cancel', json.dumps({'job_id': job_id}), 'cancel_command')
        agent = self.agent(completion(None, [poll]), completion(None, [cancel]), completion('stopped'))

        def submit():
            if ready.wait(3):
                pending.set()

        worker = threading.Thread(target=submit)
        worker.start()
        try:
            self.assertTrue(agent.run('wait for test', interactive=True))
        finally:
            worker.join()
        tool, followup = agent.client.requests[1]['messages'][-2:]
        self.assertEqual(tool['tool_call_id'], 'poll')
        self.assertFalse(json.loads(tool['content'])['complete'])
        self.assertEqual(followup['content'], 'stop that test')
        self.ui.notice.assert_any_call('追加输入已加入本轮，已停止等待，未取消后台任务。')

    def test_noninteractive_waits_for_job_and_observes_timeout(self):
        command = self.python_command('import time; time.sleep(10)')
        launch = call('launch', json.dumps({'command': command, 'timeout': .15, 'yield_time_ms': 0}), 'run_command')
        agent = self.agent(completion(None, [launch]), completion('premature'), completion('timed out'))
        self.assertTrue(agent.run('verify', interactive=False))
        result = json.loads(agent.client.requests[-1]['messages'][-1]['content'])
        self.assertEqual(result['status'], 'timed_out')

    def test_default_command_waits_without_model_or_runtime_poll(self):
        command = self.python_command("import time; time.sleep(.15); print('finished')")
        launch = call('launch', json.dumps({'command': command, 'timeout': STARTUP_TIMEOUT}), 'run_command')
        agent = self.agent(completion(None, [launch]), completion('verified'))
        with patch('miniagent.core.INTERACTIVE_WAIT_MS', 10):
            self.assertTrue(agent.run('verify', interactive=True))
        self.assertEqual(len(agent.client.requests), 2)
        results = [m for m in self.session.messages if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in results], ['launch'])
        result = json.loads(results[0]['content'])
        self.assertTrue(result['complete'])
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['output'].strip(), 'finished')
        observed, body = parse_observation(agent.client.requests[-1]['messages'][-1]['content'])
        self.assertTrue(observed['ok'])
        self.assertEqual((body or '').strip(), 'finished')

    def test_default_wait_can_outlast_the_interactive_budget(self):
        started = self.manager.run(self.python_command('import time; time.sleep(.2); print("finished")'),
                                   background=True)
        poll = call('poll', json.dumps({'job_id': started['job_id']}),
                    'poll_command')
        agent = self.agent(completion(None, [poll]), completion('verified'))
        with patch('miniagent.core.INTERACTIVE_WAIT_MS', 10):
            self.assertTrue(agent.run('wait for the result', interactive=True))
        result, body = parse_observation(agent.client.requests[-1]['messages'][-1]['content'])
        self.assertTrue(result['complete'])
        self.assertIn('finished', body or '')

    def test_launch_only_can_finish_while_job_is_live(self):
        command = self.python_command('import time; time.sleep(10)')
        run = call('launch', json.dumps({'command': command, 'purpose': 'launch'}), 'run_command')
        agent = self.agent(completion(None, [run]), completion('started'))
        self.assertTrue(agent.run('start only', interactive=True))
        result = json.loads(agent.client.requests[-1]['messages'][-1]['content'])
        self.assertEqual(result['purpose'], 'launch')
        self.assertFalse(result['complete'])
        self.assertEqual(self.manager.completion_blockers(), [])

    def test_marker_split_and_native_end_turn_are_explicit(self):
        pieces = []
        display = MessageDisplay(pieces.append)
        for fragment in ["[com", "ment", "ary]", "hello"]:
            display.feed(fragment)
        self.assertEqual("".join(pieces), "hello")
        self.assertEqual(classify({"role": "assistant", "content": "progress"}, False)["phase"], "commentary")
        self.assertEqual(classify({"role": "assistant", "content": "done"}, True)["phase"], "final_answer")
        with self.assertRaises(ValueError):
            classify({"role": "assistant", "content": "[final_answer] done"}, False)

    def test_terminal_marker_on_its_own_line_ends_the_turn(self):
        marked = completion("[commentary]\nChecked the files\n\n[final_answer]\nAll tests pass")
        marked["choices"][0]["message"].pop("phase")
        agent = self.agent(marked)
        self.assertTrue(agent.run("check"))
        self.assertEqual(len(agent.client.requests), 1)
        stored = self.session.messages[1]
        self.assertEqual(stored["phase"], "final_answer")
        self.assertEqual(stored["content"], "Checked the files\n\nAll tests pass")
        # 流式文本可能先展示行内标记；保存和重发的内容必须干净。
        shown = "".join(c.args[0] for c in self.ui.stream.call_args_list)
        self.assertTrue(shown.endswith("All tests pass"))

    def test_fenced_or_native_markers_keep_the_native_phase(self):
        fenced = classify({"role": "assistant",
                           "content": "[commentary]\nExample:\n\n```\n[final_answer]\n```"})
        self.assertEqual(fenced["phase"], "commentary")
        self.assertIn("[final_answer]", fenced["content"])
        echoed = classify({"role": "assistant",
                           "content": "[commentary]\nnote\n\n[final_answer]\ndone"}, False)
        self.assertEqual(echoed["phase"], "commentary")
        for code in ("~~~~text\n~~~\n[final_answer] example\n~~~~",
                     "````text\n```\n[final_answer] example\n````",
                     "    [final_answer] example"):
            with self.subTest(code=code):
                reply = classify({"role": "assistant", "content": "[commentary]\nExample:\n\n" + code})
                self.assertEqual(reply["phase"], "commentary")
                self.assertIn(code, reply["content"])
        finished = classify({"role": "assistant", "content": "[final_answer]\nDone\n[commentary] example"})
        self.assertEqual(finished["phase"], "final_answer")

    def test_inline_terminal_marker_gets_a_targeted_continuation(self):
        inline = completion("[commentary]\nChecked the files [final_answer] All tests pass")
        inline["choices"][0]["message"].pop("phase")
        agent = self.agent(inline, completion("All tests pass"))
        self.assertTrue(agent.run("check"))
        reminder = agent.client.requests[1]["messages"][-1]["content"]
        self.assertIn("only marker is [final_answer]", reminder)
        self.assertNotIn("Continue the current task after your commentary", reminder)
        self.assertEqual(self.session.messages[1]["phase"], "commentary")

    def test_distinct_commentary_has_room_but_cannot_loop_forever(self):
        def progress(i):
            response = completion(f"finding {i}")
            response["choices"][0]["message"]["phase"] = "commentary"
            return response
        agent = self.agent(*(progress(i) for i in range(3)), completion("done"))
        self.assertTrue(agent.run("check"))
        agent = self.agent(*(progress(i) for i in range(8)))
        self.assertFalse(agent.run("another check"))
        self.assertEqual(self.session.data["status"], "stalled")

    def test_repeated_commentary_stops_instead_of_relooping(self):
        repeated = [completion("[commentary]\nStill checking") for _ in range(3)]
        for response in repeated:
            response["choices"][0]["message"].pop("phase")
        agent = self.agent(*repeated)
        self.assertFalse(agent.run("check"))
        self.assertEqual(len(agent.client.requests), 3)
        self.assertEqual(self.session.data["status"], "stalled")

    def test_new_input_at_commentary_limit_gets_its_own_request(self):
        commentary = completion("Still checking")
        commentary["choices"][0]["message"]["phase"] = "commentary"
        agent = self.agent(commentary, commentary, commentary, completion("Done"))
        self.ui.take_pending_inputs.side_effect = [[], [], [], ["Please recap."], [], []]
        self.assertTrue(agent.run("check"))
        self.assertEqual(len(agent.client.requests), 4)
        self.assertEqual(agent.client.requests[-1]["messages"][-1], {"role": "user", "content": "Please recap."})

    def test_marked_stream_displays_before_finish_without_prefix_or_duplicates(self):
        for prefix in ('[final_answer]\n', '[commentary]\n'):
            pieces = []
            display = MessageDisplay(pieces.append, stream_final=True)
            for char in prefix:
                display.feed(char)
            display.feed('第一段')
            self.assertEqual(''.join(pieces), '第一段')
            display.feed(' second')
            display.finish({'content': '第一段 second'})
            self.assertEqual(''.join(pieces), '第一段 second')

    def test_untagged_stream_waits_for_complete_response(self):
        for metadata in ({'phase': 'final_answer'}, {'phase': 'commentary'}, {}):
            pieces = []
            display = MessageDisplay(pieces.append, stream_final=True)
            display.feed('answer')
            self.assertEqual(pieces, [])
            display.finish({'content': 'answer', **metadata})
            self.assertEqual(''.join(pieces), 'answer')

    def test_blocked_final_stream_remains_hidden(self):
        pieces = []
        display = MessageDisplay(pieces.append, stream_final=False)
        for part in ('[final', '_answer]', '\n', 'premature success'):
            display.feed(part)
        display.finish({'content': 'premature success'}, admitted=False)
        self.assertEqual(pieces, [])

    def test_default_batch_budget_pages_results_without_losing_archive_or_pairing(self):
        calls = [call(str(i), "{}", "search_text") for i in range(4)]
        self.session.messages.extend([{"role": "user", "content": "inspect"}, completion(None, calls)["choices"][0]["message"]])
        for entry in calls:
            self.session.messages.append({"role": "tool", "tool_call_id": entry["id"],
                                          "content": json.dumps({"ok": True, "output": "x" * 220000})})
        archive = copy.deepcopy(self.session.messages)
        agent = self.agent()
        self.assertEqual(agent.context_tokens, 300000)
        self.assertEqual(agent.compaction_threshold(), 256000)
        messages = agent.request_messages()
        self.assertLessEqual(agent._size([*messages, self.tools.schemas]), agent.input_budget)
        self.assertEqual(validate_and_repair(messages), messages)
        self.assertEqual(self.session.messages, archive)
        result = json.loads(messages[-1]["content"])
        self.assertEqual(result["result_ref"], "3")
        full = self.tools.execute("read_tool_result", {"tool_call_id": "3", "offset": 100, "limit": 200})
        self.assertEqual(full["content"], archive[-1]["content"][100:300])

    def test_parallel_reads_finish_before_mutation_and_observations_stay_ordered(self):
        barrier = threading.Barrier(2)
        events = []
        main_thread = threading.get_ident()

        def read(path, **kwargs):
            barrier.wait(timeout=3)
            events.append(path)
            return {"ok": True, "path": path}

        calls = [call("a", '{"path":"a"}', "read_file"), call("b", '{"path":"b"}', "read_file"),
                 call("write", '{"path":"out","content":"ok"}', "write_file")]
        self.tools.approve = lambda *args: len(events) == 2 and threading.get_ident() == main_thread
        with patch.object(self.tools, "_read_file", side_effect=read):
            self.assertTrue(self.agent(completion(None, calls), completion("done")).run("work"))
        self.assertEqual([m["tool_call_id"] for m in self.session.messages if m["role"] == "tool"], ["a", "b", "write"])
        self.assertEqual((self.root / "out").read_text(), "ok")

    def test_read_only_schema_and_runtime_both_exclude_mutations(self):
        self.tools.permission_mode = lambda: 'read-only'
        names = {item['function']['name'] for item in self.tools.schemas}
        self.assertIn('read_file', names)
        self.assertIn('poll_command', names)
        self.assertNotIn('run_command', names)
        for name, args in [('run_command', {'command': 'echo forbidden'}),
                           ('write_file', {'path': 'forbidden', 'content': 'bad'}),
                           ('edit_file', {'path': 'forbidden', 'edits': [{'old_text': 'a', 'new_text': 'b'}]})]:
            result = self.tools.execute(name, args)
            self.assertEqual(result['error_code'], 'PERMISSION_DENIED')
        self.assertFalse((self.root / 'forbidden').exists())

    def test_unicode_output_reserve_is_counted_in_token_budget(self):
        from miniagent.budget import estimate_tokens
        agent = self.agent()
        self.assertEqual(agent.input_budget, 300000 - 32768 - 4096)
        self.assertGreater(estimate_tokens('\u4e2d' * 500), estimate_tokens('a' * 500))


if __name__ == "__main__":
    unittest.main()
