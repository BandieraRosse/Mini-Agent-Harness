"""Independent behavior checks, supplied to a fresh interpreter outside the task tree."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
import unittest


def page(raw, *, retained=(0, b''), reason=None, code=0, offset=0, limit=256, mode='page'):
    from miniagent.processes import ProcessManager
    gap, tail = retained
    job = SimpleNamespace(output=raw, tail=tail, total_bytes=len(raw)+len(tail)+gap, dropped_bytes=gap,
                          reason=reason, process=SimpleNamespace(returncode=code), capture_error=None,
                          lock=RLock(), done=SimpleNamespace(is_set=lambda: True), started=0, ended=1,
                          job_id='aabbccddeeff', purpose='task', timeout=1, cwd=Path.cwd())
    with ProcessManager(Path.cwd(), lambda *_: False, str) as manager:
        return manager._result(job, offset, limit, mode)


def details(name, args, result, **kwargs):
    from miniagent.presentation import ToolRecord, _tool_details
    record = ToolRecord(name, args, result, **kwargs)
    return ''.join(text for _, text in _tool_details(record, result))


class Contracts(unittest.TestCase):
    def test_unicode(self):
        raw = 'a中😀z'.encode()
        first = page(raw, limit=6)
        self.assertEqual((first['output'], first['next_offset']), ('a中', 4))
        self.assertEqual(page(raw, offset=4)['output'], '😀z')
        self.assertEqual(page(raw, offset=6)['next_offset'], 4)

    def test_gap(self):
        from miniagent.command_output import find_retained
        job = SimpleNamespace(output=b'abc', tail=b'def', total_bytes=13)
        result = page(b'abc', retained=(7, b'def'), offset=3)
        self.assertEqual(result['output'], 'def')
        self.assertEqual(result['skipped_range'], dict(start=3, end=10))
        self.assertEqual(find_retained(job, b'ef', 0), 11)
        self.assertIsNone(find_retained(job, b'cd', 0))

    def test_tail(self):
        raw = b'a' * 512 + '中'.encode()
        for code, length in [(0, 128), (1, 64)]:
            result = page(raw, code=code, mode='head_tail')
            self.assertEqual(result['output'], 'a' * length)
            self.assertEqual(result['output_tail_offset'], len(raw) - (256-length))
            self.assertEqual(result['output_tail'].encode(), raw[result['output_tail_offset']:])

    def test_timeout(self):
        for reason, error in [('timed_out', 'COMMAND_TIMEOUT'), ('cancelled', 'COMMAND_CANCELLED')]:
            result = page(b'', reason=reason)
            self.assertFalse(result['ok'])
            self.assertEqual(result['error_code'], error)
        self.assertTrue(page(b'')['ok'])

    def test_steps(self):
        text = details('run_command', dict(command='first', then=['second']),
                       dict(steps=[dict(exit_code=0), dict(exit_code=7)]))
        self.assertRegex(text, r'步骤 2\s+second')
        self.assertRegex(text, r'步骤 2 结果[^\n]*\s+.*exit 7')

    def test_image(self):
        result = dict(ok=True, resized=True, source_width=3000, source_height=800, width=1500, height=400)
        text = details('view_image', {}, result)
        self.assertIn('1500×400', text)
        self.assertIn('3000×800', text)
        self.assertNotIn('原图', details('view_image', {}, dict(result, resized=False)))

    def test_match(self):
        for cut in (True, False):
            row = dict(path='a', line=4, text='line', line_truncated=cut, context=[dict(line=5, text='next')])
            text = details('search_text', dict(query='line'), dict(matches=[row]))
            self.assertEqual('行已截断' in text, cut)
            self.assertIn('5: next', text)

    def test_poll(self):
        args = dict(command='run checks')
        self.assertIn('run checks', details('poll_command', {}, {}, poll_source=args))
        self.assertIn('run checks', details('run_command', args, {}))

    def test_timer(self):
        from miniagent.terminal_app import _timing_suffix
        self.assertNotIn(' · 9s · ', _timing_suffix(9, 9))
        self.assertIn('任务累计', _timing_suffix(9, 9))
        self.assertIn(' · 9s · ', _timing_suffix(9, 12))
        self.assertIn('9s', _timing_suffix(9, None))

    def test_defaults(self):
        from miniagent.tools import ToolRegistry
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'a.txt').write_bytes(b'hit\n' * 70)
            tools = ToolRegistry(root, None, lambda *_: False, str)
            schemas = {item['function']['name']: item['function'] for item in tools.schemas}
            for name, param, key, limit in [('read_file', {}, 'content', 48), ('search_text', {'query': 'hit'}, 'matches', 20)]:
                self.assertIn(str(limit), str(schemas[name]))
                for extra, count in [({}, limit), ({'limit': 3}, 3)]:
                    data = tools.execute(name, dict(path='a.txt', **param, **extra))[key]
                    self.assertEqual(len(data.splitlines() if isinstance(data, str) else data), count)

    def test_copy(self):
        from miniagent.terminal_layout import _copy_transcript_range as copy
        self.assertEqual(copy('!a   b', [(2, 5)], 0, 6, [(0, 1)]), 'a\tb')
        self.assertEqual(copy('!a   b', [(2, 5)], 3, 6), '  b')

    def test_receipt(self):
        from miniagent.compaction import tool_receipt
        call = dict(id='a', function=dict(name='run_command', arguments='{}'))
        result = dict(ok=False, exit_code=7, complete=True, output='detailed log')
        text = tool_receipt([dict(tool_calls=[call]), dict(tool_call_id='a', content=json.dumps(result))], 0)
        self.assertIn('"exit_code": 7', text)
        self.assertIn('"complete": true', text)
        self.assertNotIn('detailed log', text)


if __name__ == '__main__':
    sys.path.insert(0, str(Path.cwd()))
    unittest.main(verbosity=1)
