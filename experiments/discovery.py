"""Content-free search/read measurements. Count a result only on its first model replay."""
from __future__ import annotations

import json

try:
    from .ablation import _command_stats, _lines
except ImportError:  # verified.py launched as a script
    from ablation import _command_stats, _lines


class Discovery:
    def __init__(self):
        self.round = 0
        self.pending = {}
        self.seen = set()
        self.events = []

    def configure(self, tools, fixed):
        self.names = {s['function']['name'] for s in tools.schemas}

    def request(self, messages):
        from miniagent.budget import estimate_tokens
        self.round += 1
        for message in messages:
            if message['role'] == 'tool':
                event = self.pending.pop(message['tool_call_id'], None)
                if event is not None:
                    event['tokens'] = estimate_tokens(message['content'])

    def observe(self, calls, results):
        outputs = {m['tool_call_id']: m for m in results}
        for call in calls:
            func = call['function']
            name = func['name'] if func['name'] in self.names else 'other'
            event = dict(turn=self.round, tool=name)
            self.events.append(event)
            self.pending[call['id']] = event
            result = json.loads(outputs[call['id']]['content'])
            try:
                args = json.loads(func['arguments'])
            except (ValueError, TypeError):
                continue
            if not isinstance(args, dict) or not result.get('ok'):
                continue
            if name == 'run_command' and isinstance(args.get('command'), str):
                event['category'] = _command_stats(args, result)['category']
            if name in ('read_file', 'search_text'):
                event['explicit'] = 'limit' in args
                for field in ('limit', 'max_tokens', 'context_lines'):
                    if type(args.get(field)) is int:
                        event[field] = args[field]
                event['more'] = bool(result.get('truncated'))
                event['budget'] = result.get('cut_reason') in ('tokens', 'chars', 'output_budget')
                lines = list(_lines(name, args, result))
                before = len(self.seen)
                self.seen.update(lines)
                event.update(lines=len(lines), repeat=len(lines) - len(self.seen) + before)
