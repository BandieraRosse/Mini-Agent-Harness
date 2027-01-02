"""Linearize a small subset of inline and display math without running TeX."""
import re

from .math_layout import render_display


_MAX_LENGTH = 4096
_PAIRS = {r'\[': r'\]', '$$': '$$', '[': ']'}
_COMMAND = re.compile(r'\\(?:(?:text|mathrm|frac|sqrt|operatorname|boxed)\s*\{|begin\{aligned\})')
_FONTS = {r'\mathbf', r'\mathit', r'\mathrm', r'\boldsymbol', r'\bm'}
_ACCENTS = {
    r'\vec': '\u20d7', r'\hat': '\u0302', r'\dot': '\u0307', r'\ddot': '\u0308', r'\bar': '\u0304',
}
_WRAPPERS = _FONTS | _ACCENTS.keys() | {r'\boxed'}
_SCRIPTS = {
    '^': str.maketrans('0123456789+-', '⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻'),
    '_': str.maketrans('0123456789+-', '₀₁₂₃₄₅₆₇₈₉₊₋'),
}
# Text labels are opaque: C++ is not a pair of additions.
_TOKEN = re.compile(r'\\(?:text|mathrm|operatorname) *\{(?:[^{}\\]|\\%)+\}|'
                    r'\\(?:left[(\[]|right[)\]])|\\[A-Za-z]+|\\[,;:! %]|.')
_SYMBOLS = {
    'alpha': 'α', 'beta': 'β', 'gamma': 'γ', 'delta': 'δ', 'epsilon': 'ε', 'zeta': 'ζ',
    'eta': 'η', 'theta': 'θ', 'iota': 'ι', 'kappa': 'κ', 'lambda': 'λ', 'mu': 'μ',
    'nu': 'ν', 'xi': 'ξ', 'pi': 'π', 'rho': 'ρ', 'sigma': 'σ', 'tau': 'τ', 'upsilon': 'υ',
    'phi': 'φ', 'chi': 'χ', 'psi': 'ψ', 'omega': 'ω', 'Gamma': 'Γ', 'Delta': 'Δ',
    'Theta': 'Θ', 'Lambda': 'Λ', 'Xi': 'Ξ', 'Pi': 'Π', 'Sigma': 'Σ', 'Phi': 'Φ',
    'Psi': 'Ψ', 'Omega': 'Ω', 'infty': '∞', 'sum': '∑', 'prod': '∏', 'int': '∫',
    'partial': '∂', 'nabla': '∇', 'forall': '∀', 'exists': '∃', 'ldots': '…',
    'times': ' × ', 'cdot': ' · ', 'pm': ' ± ', 'le': ' ≤ ', 'leq': ' ≤ ', 'ge': ' ≥ ',
    'geq': ' ≥ ', 'ne': ' ≠ ', 'neq': ' ≠ ', 'approx': ' ≈ ', 'in': ' ∈ ', 'notin': ' ∉ ',
    'to': ' → ', 'rightarrow': ' → ', 'Rightarrow': ' ⇒ ', 'leftarrow': ' ← ',
    'iff': ' ⇔ ', 'implies': ' ⇒ ', 'Leftrightarrow': ' ⇔ ', '%': '%',
    'quad': ' ', 'qquad': ' ', ',': ' ', ';': ' ', ':': ' ', ' ': ' ', '!': '',
}


def _argument(tokens, depth):
    if tokens and tokens[-1] == ' ':
        tokens.pop()
    if depth >= 16 or not tokens or tokens.pop() != '{':
        raise ValueError
    value = _expression(tokens, depth + 1)
    if not value or not tokens or tokens.pop() != '}':
        raise ValueError
    return value


def _operand(value):
    # Keep compound numerators and denominators grouped, including nested ratios.
    return value if re.fullmatch(r'\w+(?:\(\w+\))?', value) else f'({value})'


def _fraction(tokens, depth, parts):
    top = _operand(_argument(tokens, depth))
    bottom = _operand(_argument(tokens, depth))
    ratio = f'{top} / {bottom}'
    # A standalone ratio or the entire RHS needs no extra parentheses.
    if not tokens or tokens[-1] == '}':
        if not parts or ''.join(parts).rstrip().endswith('='):
            return ratio
    return f'({ratio})'


def _script(marker, tokens, depth):
    if not tokens or tokens[-1] in ('}', '_', '^'):
        raise ValueError
    if tokens[-1] == '{':
        value = _argument(tokens, depth)
    elif tokens[-1].isascii() and tokens[-1].isdigit():
        value = tokens.pop()
    else:
        return marker
    # Never turn two consecutive powers (x^2^3) into a different exponent (x²³).
    if tokens and tokens[-1] == marker:
        raise ValueError
    if re.fullmatch(r'[+-]? *[0-9]+', value):
        return value.replace(' ', '').translate(_SCRIPTS[marker])
    return marker + (value if value.isalnum() else f'({value})')


def _decorated(command, tokens, depth):
    # Symbol commands (including Greek letters) have already become single tokens.
    if tokens and tokens[-1] == ' ':
        tokens.pop()
    if depth >= 16 or not tokens:
        raise ValueError
    token = tokens[-1]
    if token == '{':
        value = _argument(tokens, depth)
    elif token in _FONTS or token in _ACCENTS:
        value = _decorated(tokens.pop(), tokens, depth + 1)
    elif len(token) == 1 and token.isalnum():
        value = tokens.pop()
    else:
        raise ValueError
    if command in _FONTS:
        return value
    # A combining mark on the last character would misrepresent a whole group.
    if len(value) != 1 or not value.isalnum():
        raise ValueError
    return value + _ACCENTS[command]


def _wrapped(command, tokens, depth, parts):
    if command == r'\boxed':
        value = _argument(tokens, depth)
    else:
        value = _decorated(command, tokens, depth)
        if command in _ACCENTS:
            return value
    # Dropping a wrapper in a product or before a power must not change its scope.
    if (not tokens or tokens[-1] == '}') and (not parts or parts[-1].strip() == '='):
        return value
    return _operand(value)


def _expression(tokens, depth=0):
    parts = []
    while tokens and tokens[-1] != '}':
        token = tokens.pop()
        if token == r'\frac':
            parts.append(_fraction(tokens, depth, parts))
        elif token == r'\sqrt':
            parts.append(f'√({_argument(tokens, depth)})')
        elif token in _WRAPPERS:
            parts.append(_wrapped(token, tokens, depth, parts))
        elif token.endswith('}'):
            parts.append(token.partition('{')[2][:-1].replace(r'\%', '%'))
        elif token in _SCRIPTS:
            parts.append(_script(token, tokens, depth))
        elif token.startswith('\\') or token == '{':
            raise ValueError
        elif token in ('+', '=', '<', '>'):
            parts.append(f' {token} ')
        else:
            parts.append(token)
    return ' '.join(''.join(parts).split())


def _tokens(body):
    # Only drop sizing commands around paired, visible delimiters.
    closing = []
    for token in _TOKEN.findall(' '.join(body.split())):
        if token in (r'\left(', r'\left['):
            closing.append(')' if token[-1] == '(' else ']')
            yield token[-1]
        elif token in (r'\right)', r'\right]'):
            if not closing or closing.pop() != token[-1]:
                raise ValueError
            yield token[-1]
        elif token.startswith('\\'):
            yield _SYMBOLS.get(token[1:], token)
        else:
            yield token
    if closing:
        raise ValueError


def render_math(body):
    """Return None for unsupported input so callers can preserve both delimiters."""
    if not body or len(body) > _MAX_LENGTH or re.search(r'[`"$&#]|(?<!\\)%', body):
        return None
    try:
        tokens = list(_tokens(body))
        tokens.reverse()
        value = _expression(tokens)
    except ValueError:
        return None
    return None if tokens else value


def _end(lines, index, closing):
    # Bound lookahead during streaming. Never search past a paragraph or fence.
    limit = min(len(lines), index + 65)
    for end in range(index + 1, limit):
        line = lines[end].strip()
        if line == closing:
            return end, True
        if not line or line in _PAIRS or line.startswith(('```', '~~~')):
            return end, False
    return limit, False


def math_block(lines, index, width=100):
    """Return the next line and fragments, or defer to ordinary Markdown."""
    raw = lines[index]
    if raw.startswith(('    ', '\t')):
        return
    marker = raw.strip()
    if marker in _PAIRS:
        end, closed = _end(lines, index, _PAIRS[marker])
        body = ''.join(lines[index + 1:end]).strip()
        if marker == '[' and (not closed or not _COMMAND.search(body)):
            return
        if not closed:
            # Preserve row separators and Markdown-like operators while streaming.
            return end, [('', ''.join(lines[index:end]))]
    elif marker.startswith((r'\[', '$$')) and marker.endswith(_PAIRS[marker[:2]]):
        end = index
        body = marker[2:-2].strip()
        if marker.startswith(r'\[') and not re.search(r'[\\=+^_*/]', body):
            return
    else:
        return
    value = render_display(body, width, render_math) if len(body) <= _MAX_LENGTH else None
    if not value:
        return end + 1, [('', ''.join(lines[index:end + 1]))]
    newline = '\n' if lines[end].endswith('\n') else ''
    return end + 1, [('class:md.math', value + newline)]
