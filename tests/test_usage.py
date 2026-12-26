import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from miniagent.budget import model_history
from miniagent.capabilities import capability_status
from miniagent.config import Config
from miniagent.usage import history, report, summarize


def call(key, name, **args):
    return {'id': key, 'function': {'name': name, 'arguments': json.dumps(args)}}


def result(key, **fields):
    return {'role': 'tool', 'tool_call_id': key, 'content': json.dumps(fields)}


class UsageTests(unittest.TestCase):
    def test_repeated_reads_and_private_metadata(self):
        reads = [call(k, 'read_file', path='private') for k in ('a', 'b')]
        messages = [{'role': 'assistant', 'tool_calls': reads}]
        for key in ('a', 'b'):
            messages.append(dict(result(key, ok=True, path='private', content='secret', next_offset=9,
                                        truncated=True), parallel=True, tool_ms=15))
        rows = summarize({'messages': messages})
        row = rows['read_file']
        for field in ('same_args', 'repeat', 'overlap', 'repeat_cut'):
            self.assertEqual(row[field], 1)
        self.assertEqual(rows['total']['parallel'], 2)
        self.assertEqual(rows['total']['batch'], 2)
        text = '\n'.join(report(rows))
        self.assertIn('15.0ms', text)
        self.assertNotIn('private', text)
        self.assertNotIn('secret', text)
        self.assertEqual(set(list(model_history(messages))[-1]), {'role', 'content', 'tool_call_id'})

    def test_formats_failures_and_unknown(self):
        messages = [{'role': 'assistant', 'tool_calls': [call('a', 'create_file'), call('b', 'apply_patch'),
                     call('c', 'repair_patch')], 'responses_items': [
                         dict(type='custom_tool_call', call_id='a'), dict(type='function_call', call_id='b')]},
                    result('a', ok=True), result('b', ok=False, error_code='EDIT_CONFLICT'), result('c'),
                    {'role': 'assistant', 'tool_calls': [call('d', 'run_command', command=".venv/bin/python - <<'PY'"),
                     call('e', 'run_command', command='echo python -c private')]},
                    result('d', ok=True), result('e', ok=False, error_code='private')]
        rows = summarize({'messages': messages, 'turn_usage': {'0': {'requests': 2}}})
        self.assertEqual(rows['Grammar']['ok'], 1)
        self.assertEqual(rows['JSON']['failed'], 1)
        self.assertEqual(rows['协议未知']['unknown'], 1)
        self.assertEqual(rows['errors'], {'EDIT_CONFLICT': 1, '未知': 1})
        self.assertEqual(rows['total']['inline'], 1)
        self.assertEqual(rows['total']['tracked_calls'], 5)
        self.assertNotIn('private', '\n'.join(report(rows)))

    def test_workspace_filter_and_damaged_archives(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = SimpleNamespace(workspace=root, directory=root)
            (root/'broken.json').write_text('{', encoding='utf-8')
            data = dict(messages=[], id='old', updated_at='2020-01-01T00:00:00+00:00', workspace=tmp)
            (root/'old.json').write_text(json.dumps(data), encoding='utf-8')
            self.assertEqual(history(session, 7)['total']['sessions'], 0)
            self.assertEqual(history(session)['total']['sessions'], 1)
            self.assertEqual(history(session)['total']['skipped'], 1)

    def test_verified_is_not_enabled(self):
        config = Config(provider='openai', grammar_mode='off')
        agent = SimpleNamespace(client=SimpleNamespace(config=config), tools=SimpleNamespace(schemas=[]))
        text = capability_status(agent, 'off')
        self.assertIn('已验证', text)
        self.assertIn('JSON', text)
        self.assertIn('图片 关闭', text)

    def test_cache_drops_and_micro_command_streak_reporting(self):
        messages = [
            {'role': 'user', 'content': 'go'},
            {'role': 'assistant', 'tool_calls': [call('c1', 'run_command', command='echo 1')]},
            result('c1', ok=True, complete=True, exit_code=0),
            {'role': 'assistant', 'tool_calls': [call('c2', 'run_command', command='echo 2')]},
            result('c2', ok=True, complete=True, exit_code=0),
            {'role': 'assistant', 'tool_calls': [call('c3', 'run_command', command='echo 3')]},
            result('c3', ok=True, complete=True, exit_code=0),
            {'role': 'assistant', 'tool_calls': [call('c4', 'run_command', command='echo 4')]},
            result('c4', ok=True, complete=True, exit_code=0),
        ]
        mu = {
            '1': {'prompt': 20000, 'cached': 0},
            '3': {'prompt': 25000, 'cached': 20000},
            '5': {'prompt': 26000, 'cached': 2000},   # cache drop!
            '7': {'prompt': 27000, 'cached': 24000},
        }
        rows = summarize({'messages': messages, 'message_usage': mu})
        self.assertEqual(rows['total']['cache_drops'], 1)
        self.assertEqual(rows['total']['cache_hit'], 46000)
        self.assertEqual(rows['total']['cache_prompt'], 98000)
        self.assertEqual(rows['total']['max_cmd_streak'], 4)
        self.assertEqual(rows['total']['micro_cmd_turns'], 2)
        text = '\n'.join(report(rows))
        self.assertIn('中途缓存骤降 1 次', text)
        self.assertIn('最长 4 轮', text)
