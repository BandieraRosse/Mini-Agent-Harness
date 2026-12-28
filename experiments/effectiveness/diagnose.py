"""Offline collection-control experiment. Never substitutes for official grading."""
import argparse
import json
from pathlib import Path
import subprocess

IID = 'pylint-dev__pylint-4604'
IMAGE = 'swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-4604:latest'
# Run only a fixed test in a disposable container. Never source archived eval.sh.
PROGRAM = '''
import json, platform, subprocess, sys
patch, tests, control = json.load(sys.stdin)
for diff in (patch, tests):
    if diff:
        subprocess.run(['git', 'apply', '-'], input=diff.encode(), check=True)
import pylint.constants as constants
assert not hasattr(constants, 'IS_PYPY')
if control:
    constants.IS_PYPY = platform.python_implementation() == 'PyPy'
import pytest
sys.exit(pytest.main(['-q', '--tb=short', 'tests/checkers/unittest_variables.py']))
'''


def diagnose(root, wsl):
    folder = root / 'final-a'
    script, = folder.glob(f'logs/run_evaluation/*/*/{IID}/eval.sh')
    tests = script.read_text(encoding='utf-8').split("<<'EOF_114329324912'\n")[1].split('\nEOF_114329324912\n')[0]
    if tests.count('diff --git ') != 1 or not tests.startswith('diff --git a/tests/checkers/unittest_variables.py '):
        raise ValueError('Unexpected test patch')
    prefix = ['wsl.exe', '-d', 'Ubuntu', '--cd', '~', '--exec'] if wsl else []
    cmd = prefix + ['docker', 'run', '--rm', '--pull=never', '--network=none', '--cap-drop=ALL',
                    '--security-opt=no-new-privileges', '--pids-limit=256', '--memory=2g', '-i',
                    '-w', '/testbed', IMAGE, '/opt/miniconda3/envs/testbed/bin/python', '-c', PROGRAM]
    for arm in ('unmodified', 'base-final', 'base-final-b', 'final-a', 'final-b', 'cx-final', 'cx-final-b'):
        patch = '' if arm == 'unmodified' else (root / arm / (IID + '.patch')).read_text(encoding='utf-8')
        for control in (False, True):
            data = json.dumps([patch, tests, control]).encode()
            run = subprocess.run(cmd, input=data, capture_output=True, timeout=100)
            output = run.stdout.decode(errors='replace')
            if run.returncode not in (0, 1, 2) or not output or ('IS_PYPY' not in output and not control):
                raise RuntimeError(f'Invalid control run: {arm}, {control}, exit={run.returncode}')
            print(arm, 'flag' if control else 'original', run.returncode, output.splitlines()[-1], flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--wsl', action='store_true')
    args = parser.parse_args()
    diagnose(args.root, args.wsl)
