"""Opt-in paid Responses A/B. Only synthetic files, no shell, no saved conversations."""
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock

from miniagent.api import ChatClient
from miniagent.config import Config, load_saved_api_key
from miniagent.core import Agent
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from miniagent.tools.context_patch import parse_context
from miniagent.prompts import instruction


def cases():
    for name, text in [
        ('many.py', ''.join(f'item_{i:03} = {i}\n' for i in range(200))),
        ('regex.txt', ''.join(fr'^{i}\s+([\w.]+)\\path\d{{2}}$' + '\n' for i in range(25))),
        ('config.json', json.dumps({'paths': [{'pattern': r'\w+\\"'}] * 12}, indent=2) + '\n'),
        ('doc.md', '# 中文说明\n\n> 保留 **格式**。\n'),
        ('code.md', '````md\n```py\nprint("hello")\n```\n````\n'),
    ]:
        yield name, {}, {name: text}, f'Use create_file to write {name} exactly. Content between tags: <data>{text}</data>'
    for name, files in [('multi', ['a', 'b', 'c']), ('conflict', ['a']), ('noeol', ['a']), ('js', ['a.js'])]:
        old = 'const s = "\\\\old\\\"old\\\"";\n' if name == 'js' else 'old' + ('' if name == 'noeol' else '\n')
        initial = dict.fromkeys(files, old)
        yield name, initial, dict.fromkeys(files, old.replace('old', 'new')), (
            f'Files as JSON: {json.dumps(initial)}. First call apply_patch once for all files, replacing old with new. '
            'Preserve final newline state. If context changed, use repair_patch to achieve the original target.')
    yield 'mixed', {}, {'a': 'new\n'}, 'Use create_file for a containing old plus LF, apply_patch to new plus LF, then read_file to verify.'


class Fixture(ToolRegistry):
    allowed = {'apply_patch', 'repair_patch', 'create_file', 'read_file'}

    @property
    def schemas(self):
        return [s for s in super().schemas if s['function']['name'] in self.allowed]

    def execute(self, name, arguments):
        if name not in self.allowed:
            return {'ok': False}
        if name in {'apply_patch', 'repair_patch'}:
            try:
                paths = set(parse_context(arguments['patch']))
            except (ValueError, KeyError, RuntimeError):
                return {'ok': False, 'error_code': 'PATCH_SYNTAX_ERROR'}
            if self.conflict and name == 'apply_patch':
                (self.workspace / 'a').write_bytes(b'changed\n')
                self.conflict = False
        else:
            paths = {arguments.get('path')}
        if not paths <= self.targets:
            return {'ok': False}
        return super().execute(name, arguments)


def run(root, mode, name, initial, expected, prompt):
    config = Config(provider='openai', model='gpt-6.3-astra', api_mode='responses', grammar_mode=mode,
                    reasoning_effort='low', max_tokens=4096, max_retries=0)
    key = load_saved_api_key(config, root, import_legacy=False)
    if not key:
        raise SystemExit('Configure the built-in OpenAI route first')
    redact = Redactor(key)
    session = Session(root, config.provider, config.model, redact=redact, save=False)
    manager = ProcessManager(root, lambda *_: False, redact)
    tools = Fixture(root, manager, lambda *_: True, redact)
    tools.targets = set(expected)
    tools.conflict = name == 'conflict'
    for path, text in initial.items():
        (root / path).write_bytes(text.encode())
    ui = Mock(editor=None, take_pending_inputs=Mock(return_value=[]), has_pending_inputs=Mock(return_value=False))
    fixed = [{'role': 'system', 'content': instruction('instructions')}]
    agent = Agent(ChatClient(config, key), session, tools, fixed, ui, max_rounds=6)
    start = time.monotonic()
    try:
        done = agent.run(prompt + ' Use context patches only. Reply OK when done.', interactive=True)
        messages = session.messages
        calls = [i['type'] for m in messages for i in m.get('responses_items', []) if i['type'].endswith('_call')]
        results = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        correct = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()} == {
            k: v.encode() for k, v in expected.items()}
        print(json.dumps(dict(case=name, mode=mode, done=bool(done), correct=correct, calls=calls,
                              first=bool(results and results[0].get('ok')), seconds=round(time.monotonic()-start, 2),
                              errors=[r.get('error_code') for r in results if not r.get('ok')],
                              rounds=sum(m['role'] == 'assistant' for m in messages), usage=session.data['usage'])), flush=True)
    finally:
        manager.close()
        session.close()


if __name__ == '__main__':
    for index, case in enumerate(cases()):
        for mode in (('off', 'on') if index % 2 == 0 else ('on', 'off')):
            with tempfile.TemporaryDirectory() as folder:
                run(Path(folder), mode, *case)
