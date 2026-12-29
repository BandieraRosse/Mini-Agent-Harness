"""Linearize a small subset of inline and display math without running TeX."""
import re


_PAIRS = {r'\[': r'\]', '$$': '$$', '[': ']'}
_COMMAND = re.compile(r'\\(?:text|mathrm|frac|sqrt)\s*\{')
# Text labels are opaque: C++ is not a pair of additions.
_TOKEN = re.compile(r'\\(?:text|mathrm) *\{[^{}\\]+\}|\\(?:left[(\[]|right[)\]])|\\[A-Za-z]+|\\[,;:! ]|.')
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


def _expression(tokens, depth=0):
    parts = []
    while tokens and tokens[-1] != '}':
        token = tokens.pop()
        if token == r'\frac':
            parts.append(_fraction(tokens, depth, parts))
        elif token == r'\sqrt':
            parts.append(f'√({_argument(tokens, depth)})')
        elif token.endswith('}'):
            parts.append(token.partition('{')[2][:-1])
        elif token in ('_', '^') and tokens and tokens[-1] == '{':
            value = _argument(tokens, depth)
            parts.append(token + (value if value.isalnum() else f'({value})'))
        elif token.startswith('\\') or token == '{':
            raise ValueError
        elif token in ('+', '='):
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
    if not body or len(body) > 4096 or re.search(r'[`"$%&#]', body):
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
    for end in range(index + 1, min(len(lines), index + 65)):
        line = lines[end].strip()
        if line == closing:
            return end
        if not line or line in _PAIRS or line.startswith(('```', '~~~')):
            break


def math_block(lines, index):
    """Return the next line and fragments, or defer to ordinary Markdown."""
    raw = lines[index]
    if raw.startswith(('    ', '\t')):
        return
    marker = raw.strip()
    if marker in _PAIRS:
        end = _end(lines, index, _PAIRS[marker])
        if end is None:
            if marker != '[':
                return index + 1, [('', raw)]
            return
        body = ''.join(lines[index + 1:end]).strip()
        if marker == '[' and not _COMMAND.search(body):
            return
    elif marker.startswith((r'\[', '$$')) and marker.endswith(_PAIRS[marker[:2]]):
        end = index
        body = marker[2:-2].strip()
        if marker.startswith(r'\[') and not re.search(r'[\\=+^_*/]', body):
            return
    else:
        return
    value = render_math(body)
    if not value:
        return end + 1, [('', ''.join(lines[index:end + 1]))]
    newline = '\n' if lines[end].endswith('\n') else ''
    return end + 1, [('class:md.math', value + newline)]
