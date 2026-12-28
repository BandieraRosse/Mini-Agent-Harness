"""Advisory reading costs plus deterministic docs and test-size checks."""
import argparse
import ast
import json
from pathlib import Path
import re
import subprocess
import sys

from miniagent.budget import estimate_tokens
from scripts import check_complexity as complexity, check_docs, dev

ROOTS = ('miniagent', 'scripts', 'experiments', 'tests')
TOPICS = {
    'tools': ('tools/', 'processes', 'command_output', 'security', 'sudo', 'windows_job'),
    'terminal': ('terminal', 'input', 'ui', 'composer', 'presentation', 'tool_details', 'transcript', 'activity'),
    'usage': ('cli', 'settings', 'config', 'capabilities', 'commands', 'model_menu', 'web'),
    'knowledge': ('profiles', 'rag/', 'management'),
    'distribution': ('updates',),
    'clarification': ('clarification',),
}


def topic(name):
    if name.startswith('scripts/'):
        return 'distribution' if Path(name).stem in ('release', 'install', 'build_release') else 'development'
    module = name.removeprefix('miniagent/')
    return next((doc for doc, prefixes in TOPICS.items() if module.startswith(prefixes)), 'architecture')


def review(name, changed):
    doc = f'docs/{topic(name)}.md'
    tests = dev.select_tests([name])
    targets = 'full suite' if tests == dev.TESTS else ', '.join(t.removeprefix('tests.') for t in tests[1:])
    if doc not in changed:
        print(f'{name}: review {doc} if behavior changed; tests: {targets}')


def test_size_errors(root=Path('tests')):
    for path in sorted(root.rglob('*.py')):
        size = len(path.read_text(encoding='utf-8-sig').splitlines())
        if size > 1000:
            yield f'{path.as_posix()}: {size} test lines > 1000'


def spans(source):
    lines = source.splitlines()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
            size = estimate_tokens('\n'.join(lines[start - 1:node.end_lineno]))
            yield node.name, start, node.end_lineno, size


def changed_ranges(name):
    """Diff the worktree against HEAD, including staged changes. New files use all lines."""
    diff = subprocess.check_output(['git', 'diff', '--no-ext-diff', '--no-textconv', '-U0', 'HEAD', '--', name])
    for start, count in re.findall(rb'^@@ -[\d,]+ \+(\d+)(?:,(\d+))? @@', diff, re.M):
        yield int(start), int(start) + max(1, int(count or 1)) - 1


def touches(ranges, start, end):
    return not ranges or any(left <= end and start <= right for left, right in ranges)


def source_notes(path, ranges):
    source = path.read_text(encoding='utf-8-sig')
    count = len(source.splitlines())
    limit = 700 if path.parts[0] == 'tests' else 500
    if count > limit:
        print(f'{path.as_posix()}: {count} lines' + ('; review responsibilities' if count > 600 else ''))
    for name, start, end, tokens in spans(source):
        if (end - start + 1 > 80 or tokens > 1200) and touches(ranges, start, end):
            print(f'{path.as_posix()}:{start}: {name}: {end - start + 1} lines, ~{tokens} tokens')
    return count


def complexity_notes(folder, paths, selected):
    if folder == 'miniagent':
        if selected is None:
            current = complexity.exceptions(paths)
            print(f'{len(current)} core exceptions')
            baseline = json.loads(complexity.BASELINE.read_text(encoding='utf-8'))
            for note in complexity.slack(baseline, current):
                print(note)
        return
    for name, row in complexity.exceptions(paths).items():
        if ':' in name:
            print(f'{name}: {row}')


def code_report(selected):
    for folder in ROOTS:
        paths = sorted(p for p in Path(folder).rglob('*.py') if selected is None or p.as_posix() in selected)
        if not paths:
            continue
        total = 0
        for path in paths:
            name = path.as_posix()
            if selected is not None and folder in ('miniagent', 'scripts'):
                review(name, selected)
            total += source_notes(path, list(changed_ranges(name)) if selected is not None else [])
        complexity_notes(folder, paths, selected)
        print(f'{folder}: {len(paths)} files, {total} lines')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--changed', action='store_true', help='scope advice, never narrow the integrity checks')
    selected = dev.changed_paths() if parser.parse_args().changed else None
    documents, errors = check_docs.inspect_docs()
    errors.extend(test_size_errors())
    for error in errors:
        print(error)
    code_report(selected)
    if selected is not None:
        for name in documents.keys() & selected:
            doc = documents[name]
            ranges = list(changed_ranges(name))
            boundaries = [row[0] - 1 for row in doc.sections[1:]] + [sys.maxsize]
            doc.sections = [row for row, end in zip(doc.sections, boundaries) if touches(ranges, row[0], end)]
    check_docs.report(documents, selected)
    print(f'{len(documents)} documents checked; {len(errors)} integrity errors')
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
