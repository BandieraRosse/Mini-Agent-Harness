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
    def test_overlapping_pages_keep_boundaries_and_pointer_targets_visible(self):
        messages = page("one", 1, 100) + page("two", 51, 150) + page("three", 101, 200)
        original = copy.deepcopy(messages)
        projected = list(model_history(messages))
        self.assertEqual(projected[:2], list(model_history(messages[:2])))
        self.assertEqual(original, messages)
        for index, source, start in ((3, "one", 51), (5, "two", 101)):
            meta, body = parse_observation(projected[index]["content"])
            self.assertEqual((meta["from_call"], meta["reuse_lines"]), (source, [[start, start + 47]]))
            self.assertTrue(body.startswith(f"{start + 48}: "))
            self.assertEqual(meta["next_offset"], start + 100)
            old = parse_observation(projected[index - 2]["content"])[1]
            restored = [row for row in old.splitlines() if start <= int(row.partition(":")[0]) <= start + 47]
            self.assertEqual("\n".join([*restored, body]), json.loads(messages[index]["content"])["content"])

    def test_edits_and_neighbors_survive_both_prefix_and_suffix_reuse(self):
        messages = page("before", 1, 100) + page("after", 1, 100, changed=(41, 47))
        meta, body = parse_observation(list(model_history(messages))[-1]["content"])
        self.assertEqual(meta["reuse_lines"], [[1, 38], [50, 100]])
        self.assertIn("41: changed", body)
        self.assertIn("47: changed", body)
        self.assertEqual(len(body.splitlines()), 11)
        self.assertIn("39: original", body)
        self.assertIn("49: original", body)

    def test_preview_and_fragment_cases_do_not_replace_needed_content(self):
        current = page("now", 51, 150)
        for old, new, preview in (
            (page("old", 1, 100), current, 2),
            (page("old", 1, 100, column=10), current, 0),
            (page("old", 1, 100), page("now", 51, 150, column=2), 0),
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
