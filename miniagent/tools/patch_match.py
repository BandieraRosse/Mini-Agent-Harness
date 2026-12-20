"""Locate edits on an immutable file. Approximate matches are diagnostic only."""
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import islice

MAX_ERRORS = 5
PUNCT = str.maketrans("“”‘’—–−\u00a0", "\"\"''--- ")


def _matches(source, position, old, relaxed):
    for offset, (op, text, ended) in enumerate(old):
        actual, terminator = source[position + offset]
        if terminator != ended:
            return False
        if actual != text and not (relaxed and op == " " and actual.rstrip(" \t") == text.rstrip(" \t")):
            return False
    return True


def _positions(source, index, old, start, eof):
    # A deletion is always exact, even when context has trailing whitespace.
    key = max(range(len(old)), key=lambda i: len(old[i][1]))
    last = len(source) - len(old)
    for relaxed in (False, True):
        hits = []
        for offset in index.get(old[key][1].rstrip(" \t"), ()):
            pos = offset - key
            if pos < start or pos > last or (eof and pos != last):
                continue
            if _matches(source, pos, old, relaxed):
                hits.append(pos)
                if len(hits) == 2:
                    break
        if hits:
            return hits
    return []


def _normal(text):
    return text[:240].strip().translate(PUNCT)


def _nearest(source, index, old, start):
    # Bound similarity work, especially on generated files and very long lines.
    candidates = set()
    for offset, (_, text, _) in enumerate(old[:8]):
        key = _normal(text)
        if not key:
            continue
        exact = index.get(text.rstrip(" \t"))
        if exact:
            candidates.update(islice((i - offset for i in exact if i >= start + offset), 24))
            continue
        prefix = key.split("(", 1)[0][:12]
        matches = (i - offset for i in range(start + offset, len(source))
                   if _normal(source[i][0]).startswith(prefix))
        candidates.update(islice(matches, 24))
    if len(source) - start <= 120:
        candidates.update(range(start, len(source)))
    best, nearest = 0.35, None
    for pos in sorted(candidates):
        lines = list(zip(old[:8], source[pos:pos + 8]))
        score = sum(SequenceMatcher(None, _normal(t), _normal(a)).ratio()
                    for (_, t, _), (a, _) in lines) / min(len(old), 8)
        if score > best:
            best, nearest = score, pos
    if nearest is None:
        return {"expected": old[0][1]}
    return _difference(source, old, nearest)


def _difference(source, old, pos):
    for i, (op, text, end) in enumerate(old, pos):
        if i >= len(source):
            return dict(near_line=i + 1, expected=text, past_eof=True)
        actual, terminated = source[i]
        if op == " " and actual.rstrip(" \t") == text.rstrip(" \t") and end == terminated:
            continue
        if (text, end) != (actual, terminated):
            details = dict(near_line=i + 1, expected=text, actual=actual)
            if end != terminated:
                details["actual_terminated"] = terminated
            return details
    return dict(near_line=pos + 1, expected=old[0][1])


def _find(source, index, hunk, old, cursor):
    start = 0
    if hunk.anchor:
        anchors = [i for i in index.get(hunk.anchor.rstrip(" \t"), ())
                   if i >= cursor and source[i][0] == hunk.anchor][:2]
        if len(anchors) != 1:
            return None, dict(reason="ambiguous_anchor" if anchors else "missing_anchor",
                              expected=hunk.anchor, candidate_lines=[i + 1 for i in anchors])
        start = anchors[0] + 1
    hits = _positions(source, index, old, start, hunk.eof)
    if not hits:
        return None, dict(reason="no_match", search_start=start)
    if len(hits) > 1:
        return None, dict(reason="ambiguous", candidate_lines=[i + 1 for i in hits])
    if hits[0] < cursor:
        return None, dict(reason="overlap_or_out_of_order", near_line=hits[0] + 1)
    return hits[0], None


def _located(source, pos, body, delta):
    exact = []
    i = pos
    for op, text, end in body:
        if op == " ":
            text = source[i][0]
        exact.append((op, text, end))
        i += op != "+"
    count = sum(op != "-" for op, _, _ in body)
    return (pos + 1, i - pos, pos + delta + bool(count), count, exact)


def locate(content, path, hunks, failures):
    source = [(line.rstrip("\r\n"), line.endswith(("\n", "\r"))) for line in content.splitlines(True)]
    index = defaultdict(list)
    for i, (text, _) in enumerate(source):
        index[text.rstrip(" \t")].append(i)
    cursor = delta = 0
    located = []
    for number, hunk in enumerate(hunks, 1):
        old = [line for line in hunk.body if line[0] != "+"]
        pos, error = _find(source, index, hunk, old, cursor)
        if error:
            if len(failures) < MAX_ERRORS:
                if error["reason"] == "no_match":
                    error.update(_nearest(source, index, old, error.pop("search_start")))
                failures.append(dict(path=path, hunk=number, patch_line=hunk.line, **error))
            continue
        change = _located(source, pos, hunk.body, delta)
        located.append(change)
        cursor = pos + len(old)
        delta += change[3] - len(old)
    return located
