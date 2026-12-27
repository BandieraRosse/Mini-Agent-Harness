"""Measure the default unittest suite in a dedicated interpreter."""
from collections import defaultdict
import json
import math
from pathlib import Path
from statistics import median, pstdev
import sys
from time import perf_counter
import unittest


CACHE = Path("tmp") / f"test-profile-{sys.platform}-{sys.version_info.major}.{sys.version_info.minor}.json"


class Timings(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cases = []
        self.starts = 0

    def audit(self, event, args):
        if event == "subprocess.Popen":
            self.starts += 1

    def startTestRun(self):
        # Audit hooks last for the interpreter lifetime. Only install in this CLI.
        sys.addaudithook(self.audit)

    def startTest(self, test):
        super().startTest(test)
        self.before = self.starts
        self.started = perf_counter()

    def stopTest(self, test):
        self.cases.append((test.id(), perf_counter() - self.started, self.starts - self.before))
        super().stopTest(test)


def report(result, elapsed):
    modules = defaultdict(float)
    counts = defaultdict(int)
    for name, seconds, starts in result.cases:
        module = name.rsplit(".", 2)[0]
        modules[module] += seconds
        counts[module] += starts
    print(f"Suite {elapsed:.3f}s, {result.starts} Popen calls")
    print("Slowest cases (seconds, Popen calls)")
    for name, seconds, starts in sorted(result.cases, key=lambda row: -row[1])[:20]:
        # Discovery imports test_* at top level. Print names usable by test-repeat from ROOT.
        target = f"tests.{name}" if name.startswith("test_") else name
        print(f"{seconds:8.3f} {starts:4}  {target}")
    print("Modules (case seconds, Popen calls)")
    for name in sorted(modules, key=modules.get, reverse=True):
        print(f"{modules[name]:8.3f} {counts[name]:4}  {name}")


def update_history(path, elapsed):
    try:
        history = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(history, list) or not all(
                type(t) in (float, int) and 0 <= t < math.inf for t in history):
            history = []
    except (FileNotFoundError, ValueError):
        history = []
    history = [*history[-4:], elapsed]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history), encoding="utf-8")
    print(f"Last {len(history)} successful runs: median {median(history):.3f}s, "
          f"standard deviation {pstdev(history):.3f}s")


def main():
    started = perf_counter()
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(verbosity=0, resultclass=Timings).run(suite)
    elapsed = perf_counter() - started
    report(result, elapsed)
    if not result.wasSuccessful() or not result.testsRun:
        return 1
    try:
        update_history(CACHE, elapsed)
    except OSError as error:
        print(f"Profile history unavailable: {error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
