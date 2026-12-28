"""Check repository Markdown links and measure contiguous H1–H3 reading units."""
from dataclasses import dataclass, field
from pathlib import Path
import re
import unicodedata
from urllib.parse import unquote

from miniagent.budget import estimate_tokens

ENTRY = ('README.md', 'AGENTS.md', 'CHANGELOG.md')
SECTION_LIMITS = (1200, 2000, 3000, 4000)
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
HEADING = re.compile(r'^ {0,3}(#{1,6})\s+(.+?)\s*$')
CODE = re.compile(r'(`+)(.+?)\1')
# Single-line links, images and reference definitions. Allow one pair of URL parentheses.
LINK = re.compile(r'(?:\]\(\s*|^ {0,3}\[[^\]]+\]:\s*)(?:<([^>]+)>|((?:[^\s()]+|\([^()]*\))+))')


@dataclass
class Document:
    anchors: set[str] = field(default_factory=set)
    links: list[tuple[int, str]] = field(default_factory=list)
    sections: list[tuple[int, str, int]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def slug(title):
    text = re.sub(r'\[([^]]+)\]\([^)]*\)', r'\1', title).lower()
    return ''.join(c for c in text if c in ' _-' or unicodedata.category(c)[0] in 'LMN').replace(' ', '-')


def visible_lines(lines):
    fence = ''
    for number, line in enumerate(lines, 1):
        if fence:
            if re.fullmatch(r' {0,3}' + fence[0] + '{' + str(len(fence)) + r',}\s*', line):
                fence = ''
        elif match := FENCE.match(line):
            fence = match[1]
        else:
            yield number, line
            continue
        yield number, ''


def block_notes(rows):
    kind, count = '', 0
    for number, line in rows:
        stripped = line.strip()
        if not stripped or HEADING.match(line):
            kind, count = '', 0
            continue
        current = ('table' if stripped.startswith('|') else 'list' if re.match(r'(?:[-*+]|\d+\.)\s', stripped)
                   else 'paragraph')
        if kind != current:
            kind, count, start = current, 0, number
        limit = {'table': 32, 'list': 15, 'paragraph': 500}[kind]
        before = count
        count += len(stripped) if kind == 'paragraph' else 1
        if before <= limit < count:
            yield f'{start}: long {kind} (>{limit})'


def parse(text):
    doc = Document()
    lines = text.splitlines()
    rows = list(visible_lines(lines))
    headings = []
    for number, line in rows:
        for link in LINK.finditer(CODE.sub('', line)):
            target = link[1] or link[2]
            if not re.match(r'^(?:[\w+.-]+:|/)', target):
                doc.links.append((number, target))
        if not (match := HEADING.match(line)):
            continue
        title = re.sub(r'\s+#+$', '', match[2])
        base = anchor = slug(title)
        suffix = 0
        while anchor in doc.anchors:
            suffix += 1
            anchor = f'{base}-{suffix}'
        doc.anchors.add(anchor)
        if len(match[1]) <= 3:
            headings.append((number, title))
        elif len(match[1]) > 4:
            doc.notes.append(f'{number}: deep heading')
    for index, (number, title) in enumerate(headings):
        stop = headings[index + 1][0] - 1 if index + 1 < len(headings) else len(lines)
        doc.sections.append((number, title, estimate_tokens('\n'.join(lines[number:stop]).strip())))
    doc.notes.extend(block_notes(rows))
    level = max(sum(len(lines) > n for n in (200, 400, 600, 1000)),
                sum(len(text) > n for n in (12000, 24000, 40000, 60000)))
    if level:
        doc.notes.insert(0, f'1: L{level} ({len(lines)} lines, {len(text)} chars)')
    return doc


def check_links(root, documents):
    index = 'docs/README.md'
    indexed = {index}
    for name, doc in documents.items():
        for number, target in doc.links:
            dest, _, anchor = target.partition('#')
            dest = unquote(dest.partition('?')[0])
            path = (root / name).parent / dest if dest else root / name
            resolved = path.resolve()
            if not resolved.is_relative_to(root) or not resolved.exists():
                yield f'{name}:{number}: missing or outside repository: {target}'
                continue
            key = resolved.relative_to(root).as_posix()
            if name == index:
                indexed.add(key)
            if anchor and key in documents and unquote(anchor) not in documents[key].anchors:
                yield f'{name}:{number}: missing heading: {target}'
    if index not in documents:
        yield f'missing index: {index}'
    for name in sorted(documents.keys() - indexed):
        if name.startswith('docs/'):
            yield f'{name}: not linked from {index}'


def inspect_docs(root=Path('.')):
    root = root.resolve()
    documents, errors = {}, []
    paths = [root / name for name in ENTRY] + sorted((root / 'docs').rglob('*.md'))
    for path in paths:
        name = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeError) as exc:
            errors.append(f'{name}: cannot read UTF-8: {exc}')
            continue
        documents[name] = parse(text)
        if name == 'AGENTS.md' and (size := estimate_tokens(text)) > 3000:
            documents[name].notes.append(f'1: automatic prefix ~{size} tokens')
    errors.extend(check_links(root, documents))
    return documents, errors


def report(documents, selected=None, *, details=True):
    sizes = []
    for name, doc in documents.items():
        if selected is not None and name not in selected:
            continue
        if details:
            for note in doc.notes:
                print(f'{name}:{note}')
        for number, title, size in doc.sections:
            sizes.append(size)
            if details and size > SECTION_LIMITS[0]:
                print(f'{name}:{number}: ~{size} tokens: {title}')
    counts = ', '.join(f'>{n}: {sum(s > n for s in sizes)}' for n in SECTION_LIMITS)
    print(f'{len(sizes)} sections (max {max(sizes, default=0)}; {counts})')


def main():
    documents, errors = inspect_docs()
    print(f'{len(documents)} documents; {len(errors)} errors')
    report(documents, details=False)
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
