"""Offline contracts for independent experiments. No Docker, credentials or git history required."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from experiments.effectiveness import cases, governance, oracle, score, trials


class EffectivenessTests(unittest.TestCase):
    def trial(self, **options):
        return dict(dict(arm='a', id='x', protocol='p', run=1, outcome='pass', input=10, cached=3,
                         requests=4, output=5, read=[1, 2, 3, 4]), **options)

    def test_cost_includes_failures_and_unknowns_do_not_become_savings(self):
        a, b = self.trial(), self.trial(id='y', outcome='fail', regression=False)
        summary = score.compare([a, b])['a']
        self.assertEqual(summary['uncached_per_pass'], 14)
        self.assertEqual(summary['output_per_pass'], 10)
        self.assertEqual(summary['regression'], {'known': 1, 'yes': 0})
        self.assertEqual(summary['read'], dict(n=8, p50=2, p90=4, max=4))
        self.assertIsNone(summary['docs'])
        self.assertIsNone(summary['first_correct'])
        del b['cached']
        self.assertNotIn('uncached_per_pass', score.compare([a, b])['a'])
        self.assertNotIn('output_per_pass', score.compare([b])['a'])

    def test_incompatible_or_partial_runs_are_not_comparisons(self):
        for item in (self.trial(), self.trial(arm='b', protocol='q'), self.trial(arm='b', run=2),
                     self.trial(arm='b', cached=11), self.trial(arm='b', seconds='bad'),
                     self.trial(arm='b', read=[True]), self.trial(arm='b', outcome='complete')):
            with self.subTest(row=item), self.assertRaises(ValueError):
                score.compare([self.trial(), item])
        with self.assertRaises(ValueError):
            score.report([self.trial(suite='governance')])

    def test_archived_main_and_pilot_do_not_pool(self):
        path = Path(__file__).resolve().parents[1] / 'experiments/results/effectiveness.jsonl'
        runs = score.report(map(json.loads, path.read_bytes().splitlines()))
        data = runs['primary']
        self.assertEqual(set(data), {'base', 'candidate', 'codex'})
        self.assertEqual([entry['outcomes'] for entry in data.values()], [{'pass': 15, 'fail': 13}] * 3)
        self.assertEqual([entry['uncached'] for entry in data.values()], [557656, 506319, 781376])
        self.assertEqual(data['codex']['lost'], [('mwaskom__seaborn-3069', 2)])
        self.assertEqual(data['codex']['gained'], [('mwaskom__seaborn-3069', 1)])
        self.assertEqual(runs['pilot']['codex']['outcomes']['error'], 1)

    def test_interleaved_design_has_an_independent_contract_per_case(self):
        names = {name[5:] for name in unittest.defaultTestLoader.getTestCaseNames(oracle.Contracts)}
        self.assertEqual(names, set(cases.CASES))
        plan = list(governance.schedule())
        self.assertEqual(len(set(plan)), 48)
        for name in names:
            arms = [arm for task, _, arm in plan if task == name]
            self.assertNotEqual(arms[0], arms[1])
            self.assertEqual(arms[:2], arms[3:1:-1])

    def test_paired_plan_balances_order_and_locks_all_four_arms(self):
        plan = list(trials.design(True))
        self.assertEqual(len(plan), 96)
        self.assertEqual(len({(name, run, group) for name, run, _, _, group in plan}), 96)
        self.assertEqual(sum(r[3] == 'codex' for r in plan[::2]), 24)
        rows = [self.trial(suite='paired', arm=group, run=run, id=name) for name, run, _, _, group in plan]
        rows[0]['outcome'] = 'fail'
        scores = score.report(rows[::-1])['paired']
        self.assertEqual(scores['codex-before']['gained'], [('unicode', 1)])
        with self.assertRaises(ValueError):
            score.report([r for r in rows if r['id'] != 'timer'])

    def test_codex_stream_returns_usage_and_rejects_changed_conditions(self):
        import io
        from experiments.effectiveness import codex
        payload = dict(input=[cases.CASES['defaults'].prompt], model='fixture', reasoning=dict(effort='high'), stream=True)
        data = codex.request(json.dumps(payload), 'fixture')
        self.assertEqual(data['max_output_tokens'], 16384)
        counts = codex.respond(io.BytesIO(), codex.fixture(data))
        self.assertEqual(counts['prompt'] - counts['cached'], 80)
        for change in (dict(model='other'), dict(stream=False), dict(tools=[{'type': 'web_search'}])):
            with self.assertRaises(ValueError):
                codex.request(json.dumps(payload | change), 'fixture')
        with self.assertRaises(RuntimeError):
            codex.respond(io.BytesIO(), [])

    def test_docker_verdict_uses_oracle_not_solver_status(self):
        def verdict(code, log):
            completed = subprocess.CompletedProcess([], code, b'', log.encode())
            with patch.object(trials.subprocess, 'run', return_value=completed) as run:
                result = trials.grade('image', b'archive', 'gap')
            self.assertIn('--network=none', run.call_args.args[0])
            return result

        self.assertEqual(verdict(0, 'Ran 12 tests\nOK'), ('pass', False))
        self.assertEqual(verdict(1, 'FAIL: test_gap (Contracts)\nRan 12 tests'), ('fail', False))
        self.assertEqual(verdict(1, 'FAIL: test_tail (Contracts)\nRan 12 tests'), ('fail', True))
        self.assertEqual(verdict(124, ''), ('timeout', None))
        with self.assertRaises(RuntimeError):
            verdict(0, 'OK')

    def test_first_correct_must_use_verified_intermediate_patch(self):
        data = dict(patch='third', changes=[dict(patch=name, uncached=100 * index) for index, name in
                                              enumerate(['first', 'second', 'third'], 1)])
        with patch.object(trials, 'checkout'), patch.object(trials, 'inject'), patch.object(trials, 'bundle'), \
             patch.object(trials, 'grade', side_effect=[('fail', True), ('fail', False), ('pass', False)]):
            row = trials.assess('image', b'', 'gap', data)
        self.assertEqual(row, dict(outcome='fail', regression=True, first_correct=200))
        with self.assertRaises(ValueError):
            trials.first_correct('image', None, 'gap', dict(data, input=350, cached=100), 'pass')
        with self.assertRaises(ValueError):
            trials.first_correct('image', None, 'gap', dict(data, patch='different'), 'pass')
