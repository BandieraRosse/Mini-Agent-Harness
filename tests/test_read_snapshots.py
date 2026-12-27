"""Reuse only unchanged rows that are still visible in this very request."""
from __future__ import annotations

import copy
import json
import unittest

from miniagent.budget import model_history, parse_observation


def page(cid, start, end, *, changed=(), column=0, path="module.py", **extra):
    args = json.dumps(dict(path=path, offset=start, column=column))
    function = {"name": "read_file", "arguments": args}
    call = {"id": cid, "type": "function", "function": function}
    lines = [f"{n}: {'changed' if n in changed else 'original'} text for fixture number {n} 测试行"
             for n in range(start, end + 1)]
    result = dict(ok=True, path=path, content="\n".join(lines), offset=start, total_lines=250,
                  truncated=True, next_offset=end + 1, **extra)
    return [{"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": cid, "content": json.dumps(result)}]


class ReadSnapshotTests(unittest.TestCase):
    def test_overlapping_pages_stay_contiguous(self):
        messages = page("one", 1, 100) + page("two", 51, 150) + page("three", 101, 200)
        original = copy.deepcopy(messages)
        projected = list(model_history(messages))
        self.assertEqual(projected[:2], list(model_history(messages[:2])))
        self.assertEqual(original, messages)
        for index in (1, 3, 5):
            _, body = parse_observation(projected[index]["content"])
            self.assertEqual(body, json.loads(messages[index]["content"])["content"])

    def test_edits_reverts_and_focused_rereads_are_not_exact_repeats(self):
        messages = (page("before", 1, 100) + page("after", 1, 100, changed=(41, 47))
                    + page("revert", 1, 100) + page("focus", 35, 49)
                    + page("copy", 35, 49) + page("again", 35, 49))
        projected = list(model_history(messages))
        for index in (3, 5, 7):
            _, body = parse_observation(projected[index]["content"])
            self.assertEqual(body, json.loads(messages[index]["content"])["content"])
        for index in (9, 11):
            self.assertEqual(json.loads(projected[index]["content"])["unchanged_since"], "focus")

    def test_preview_and_fragment_cases_do_not_replace_needed_content(self):
        current = page("now", 1, 100)
        for old, new, preview in (
            (page("old", 1, 100), current, 2),
            (page("old", 1, 100, column=10), current, 0),
            (page("old", 1, 100), page("now", 1, 100, column=2), 0),
            (page("old", 1, 100, next_column=11), current, 0),
            (page("old", 1, 100, path="other.py"), current, 0),
            (page("old", 1, 60), current, 0),
        ):
            with self.subTest(prior=old[0], preview=preview):
                projected = list(model_history(old + new, preview_count=preview))
                self.assertEqual(projected[-1], list(model_history(new))[-1])

    def test_discontinuous_lines_never_match_a_complete_span(self):
        current = page("now", 51, 150)
        raw = json.loads(current[1]["content"])
        raw["content"] = raw["content"].replace("60: original", "59: original")
        current[1]["content"] = json.dumps(raw)
        result = list(model_history(page("old", 1, 150) + current))[-1]
        self.assertEqual(result, list(model_history(current))[-1])
