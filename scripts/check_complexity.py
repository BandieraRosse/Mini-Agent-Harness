"""Compare each function against reviewed limits. Run from the checkout root."""
import ast
import json
import sys
from pathlib import Path

import lizard

BASELINE = Path(__file__).with_name("complexity.json")
LIMITS = {"CCN": 15, "NLOC": 80, "args": 7, "lines": 700}


def measurements(paths=None):
    for path in sorted(Path("miniagent").rglob("*.py") if paths is None else paths):
        source = path.read_text(encoding="utf-8-sig")
        classes = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ClassDef)]
        yield path.as_posix(), {"lines": len(source.splitlines())}
        for fn in lizard.analyze_file.analyze_source_code(str(path), source).function_list:
            scope = "".join(c.name + "." for c in classes if c.lineno < fn.start_line <= c.end_lineno)
            yield f"{path.as_posix()}:{scope}{fn.name}", {
                "CCN": fn.cyclomatic_complexity, "NLOC": fn.nloc, "args": fn.parameter_count}


def exceptions(paths=None):
    result = {}
    for name, metrics in measurements(paths):
        for key, value in metrics.items():
            if value > LIMITS[key]:
                row = result.setdefault(name, {})
                row[key] = max(row.get(key, 0), value)
    return result


def slack(baseline, current):
    for name, row in baseline.items():
        for key, limit in row.items():
            value = current.get(name, {}).get(key, LIMITS[key])
            if value < limit:
                yield f'{name} {key}: review limit {limit} -> {value}'


def main():
    current = exceptions()
    if sys.argv[1:] == ["--snapshot"]:
        print(json.dumps(current, indent=2, sort_keys=True))
        return 0
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    for note in slack(baseline, current):
        print(note)
    failed = False
    print(f"{len(current)} entries above {LIMITS}")
    for name, row in current.items():
        for key, value in row.items():
            allowed = baseline.get(name, {}).get(key, LIMITS[key])
            if value > allowed:
                print(f"{name} {key} {value} > {allowed}")
                failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
