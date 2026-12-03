"""Search query language for the character archive.

Turns a search string such as

    (elf OR fairy) AND tag:fantasy -name:alter "long ears"

into a tree of terms. search_sql.py turns that tree into SQL.

Advanced syntax (parse)
-----------------------
    term term          both terms must match (AND is implicit)
    a AND b, a OR b    boolean operators (case-insensitive; also & and |)
    NOT a, -a, !a      negation
    ( ... )            grouping
    "some phrase"      a term containing spaces/operators, matched literally
    field:term         restrict a term to one field: name, author, tag, content
    field:( ... )      restrict every term of a group, e.g. tag:(elf OR fairy)
    =term              the term must be the whole name / author (author:="Some Name")
    * and ?            wildcards in unquoted terms (any run of characters / one
                       character); the pattern must then match the whole name,
                       author or tag. In content, word* matches words starting
                       with "word"; other patterns match anywhere in the text.

Terms without a field prefix are matched against the default fields chosen by
the caller. In regex mode every term is a case-insensitive POSIX regular
expression instead of literal/wildcard text.

Simple syntax (parse_simple)
----------------------------
    word word          every word must match
    "some phrase"      a phrase
    -word              exclude
    *                  wildcard inside a word

Nothing else is special there, so a plain search can never be a syntax error.
"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

FIELDS = ('name', 'author', 'tags', 'content')
DEFAULT_FIELDS = ('name', 'author', 'tags')

FIELD_ALIASES = {
    'name': 'name',
    'author': 'author',
    'creator': 'author',
    'tag': 'tags',
    'tags': 'tags',
    'content': 'content',
    'text': 'content',
}

# How a field is written by to_text()
FIELD_LABELS = {'name': 'name', 'author': 'author', 'tags': 'tag', 'content': 'content'}

MAX_QUERY_LENGTH = 2000
MAX_TERMS = 40
MAX_DEPTH = 20


class _Wildcard:
    """A wildcard marker inside Term.glob."""

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return self.name


ANY = _Wildcard('ANY')   # '*'
ONE = _Wildcard('ONE')   # '?'

_OPERATORS = {
    'and': 'AND', '&&': 'AND', '&': 'AND',
    'or': 'OR', '||': 'OR', '|': 'OR',
    'not': 'NOT',
}

# A field prefix only counts when a value follows it directly ("tag:elf").
_FIELD_RE = re.compile(r'([A-Za-z]+):(?=[^\s)])')


class QueryError(ValueError):
    """The search string could not be understood. The message is user-facing.

    position is the 1-based character the problem was found at, when known.
    """

    def __init__(self, message, position=None):
        super().__init__(message)
        self.position = position


@dataclass(frozen=True)
class Term:
    field: Optional[str]            # None -> use the caller's default fields
    text: str                       # literal text, or the regex source for a regex term
    # str / ANY / ONE parts when the term is a pattern that has to match the
    # whole value. A single str part is an exact ("=term") match.
    glob: Optional[Tuple] = None
    regex: bool = False             # text is a regular expression

    @property
    def wildcards(self):
        """True when the pattern contains * or ? (rather than being an exact match)."""
        return self.glob is not None and any(part is ANY or part is ONE for part in self.glob)


# --------------------------------------------------------------------------
# Tokenizer
# --------------------------------------------------------------------------

def _read_quoted(q, i, regex, lenient=False):
    """Read a "quoted" value starting at q[i] == '"'. Returns (text, next_index)."""
    start = i
    i += 1
    buf = []
    n = len(q)
    while i < n:
        c = q[i]
        if c == '\\' and i + 1 < n:
            nxt = q[i + 1]
            if nxt == '"':
                buf.append('"')
            elif regex:
                buf.append(c + nxt)     # keep escapes intact for the regex engine
            elif nxt == '\\':
                buf.append('\\')
            else:
                buf.append(c + nxt)
            i += 2
            continue
        if c == '"':
            return ''.join(buf), i + 1
        buf.append(c)
        i += 1
    if lenient:
        return ''.join(buf), n
    raise QueryError(f'Missing closing quote for the term starting at position {start + 1}', start + 1)


def _read_bare(q, i, regex):
    """Read an unquoted word. Returns (text, glob_parts_or_None, next_index).

    A word ends at whitespace or at a ')' that closes a group. Parentheses
    opened inside the word (e.g. "Saber(Alter)" or a regex group) belong to it.
    """
    n = len(q)
    depth = 0
    buf = []          # current literal run
    text = []         # whole word as literal text
    parts = []        # literal runs + wildcard markers
    has_wildcard = False

    def flush():
        if buf:
            parts.append(''.join(buf))
            buf.clear()

    while i < n:
        c = q[i]
        if c.isspace():
            break
        if c == '\\' and i + 1 < n and not q[i + 1].isspace():
            if regex:
                text.append(c + q[i + 1])
            else:
                buf.append(q[i + 1])
                text.append(q[i + 1])
            i += 2
            continue
        if c == '(':
            depth += 1
        elif c == ')':
            if depth == 0:
                break
            depth -= 1
        if not regex and c in '*?':
            flush()
            if c == '?':
                parts.append(ONE)
            elif not parts or parts[-1] is not ANY:
                parts.append(ANY)
            has_wildcard = True
        else:
            buf.append(c)
        text.append(c)
        i += 1

    flush()
    return ''.join(text), (tuple(parts) if has_wildcard else None), i


def tokenize(q, regex=False):
    """Split a query into (kind, value, position) tokens.

    kind is one of '(', ')', 'AND', 'OR', 'NOT', 'TERM' (value is a Term) and
    'FIELD' (value is a field name; always followed by a '(' token).
    """
    tokens = []
    i, n = 0, len(q)
    while i < n:
        c = q[i]
        if c.isspace():
            i += 1
            continue
        if c in '()':
            tokens.append((c, None, i))
            i += 1
            continue
        if c in '-!' and i + 1 < n and not q[i + 1].isspace() and q[i + 1] != ')':
            tokens.append(('NOT', None, i))
            i += 1
            continue

        start = i
        field = None
        m = _FIELD_RE.match(q, i)
        if m and m.group(1).lower() in FIELD_ALIASES:
            field = FIELD_ALIASES[m.group(1).lower()]
            i = m.end()
            if q[i] == '(':
                tokens.append(('FIELD', field, start))
                continue

        # "=value": the value has to be the whole name / author.
        exact = (not regex and q[i] == '=' and i + 1 < n
                 and not q[i + 1].isspace() and q[i + 1] != ')')
        if exact:
            i += 1

        if q[i] == '"':
            text, i = _read_quoted(q, i, regex)
            glob = None
        else:
            word_start = i
            text, glob, i = _read_bare(q, i, regex)
            if field is None and not exact:
                op = _OPERATORS.get(q[word_start:i].lower())
                if op:
                    tokens.append((op, None, start))
                    continue

        if not text:
            raise QueryError(f'Empty search term at position {start + 1}', start + 1)
        if exact and glob is None:
            glob = (text,)
        tokens.append(('TERM', Term(field, text, glob, regex), start))
    return tokens


# --------------------------------------------------------------------------
# Parser
# --------------------------------------------------------------------------
#
#   or_expr  := and_expr ( OR and_expr )*
#   and_expr := not_expr ( [AND] not_expr )*
#   not_expr := NOT not_expr | primary
#   primary  := [FIELD] '(' or_expr ')' | TERM
#
# The tree is made of tuples: ('term', Term), ('not', node),
# ('and', [nodes]) and ('or', [nodes]).

class _Parser:
    def __init__(self, tokens, query_length):
        self.tokens = tokens
        self.pos = 0
        self.query_length = query_length

    def peek(self):
        return self.tokens[self.pos][0] if self.pos < len(self.tokens) else None

    def position(self):
        if self.pos < len(self.tokens):
            return self.tokens[self.pos][2] + 1
        return self.query_length

    def parse_or(self, depth):
        nodes = [self.parse_and(depth)]
        while self.peek() == 'OR':
            self.pos += 1
            nodes.append(self.parse_and(depth))
        return nodes[0] if len(nodes) == 1 else ('or', nodes)

    def parse_and(self, depth):
        nodes = [self.parse_not(depth)]
        while True:
            kind = self.peek()
            if kind == 'AND':
                self.pos += 1
            elif kind not in ('TERM', '(', 'NOT', 'FIELD'):
                break
            nodes.append(self.parse_not(depth))
        return nodes[0] if len(nodes) == 1 else ('and', nodes)

    def parse_not(self, depth):
        negations = 0
        while self.peek() == 'NOT':
            self.pos += 1
            negations += 1
        node = self.parse_primary(depth)
        return ('not', node) if negations % 2 else node

    def parse_primary(self, depth):
        kind = self.peek()
        if kind == 'TERM':
            term = self.tokens[self.pos][1]
            self.pos += 1
            return ('term', term)
        if kind == 'FIELD':
            field = self.tokens[self.pos][1]
            self.pos += 1
            return _apply_field(self.parse_primary(depth), field)
        if kind == '(':
            if depth >= MAX_DEPTH:
                raise QueryError('Query is nested too deeply', self.position())
            open_pos = self.position()
            self.pos += 1
            if self.peek() == ')':
                raise QueryError(f'Empty parentheses at position {open_pos}', open_pos)
            node = self.parse_or(depth + 1)
            if self.peek() != ')':
                raise QueryError(f"Missing ')' for the parenthesis opened at position {open_pos}", open_pos)
            self.pos += 1
            return node
        if kind is None:
            raise QueryError('Query ends with an operator; a search term is expected after it',
                             self.query_length)
        if kind == ')':
            raise QueryError(f"Unexpected ')' at position {self.position()}", self.position())
        raise QueryError(f'Expected a search term before {kind} at position {self.position()}',
                         self.position())


def _apply_field(node, field):
    """Give every term of a group that has no field of its own the group's field."""
    if node[0] == 'term':
        term = node[1]
        return node if term.field else ('term', Term(field, term.text, term.glob, term.regex))
    if node[0] == 'not':
        return ('not', _apply_field(node[1], field))
    return (node[0], [_apply_field(child, field) for child in node[1]])


def _clean(query):
    query = (query or '').replace('\x00', '').strip()
    if len(query) > MAX_QUERY_LENGTH:
        raise QueryError(f'Query is too long (maximum {MAX_QUERY_LENGTH} characters)')
    return query


def parse(query, regex=False):
    """Parse a search string into a tree, or None if it contains no terms."""
    query = _clean(query)
    tokens = tokenize(query, regex)
    if not tokens:
        return None
    if sum(1 for t in tokens if t[0] == 'TERM') > MAX_TERMS:
        raise QueryError(f'Too many search terms (maximum {MAX_TERMS})')
    parser = _Parser(tokens, len(query))
    node = parser.parse_or(0)
    if parser.pos < len(tokens):
        # Only an unbalanced ')' can stop the parser early.
        raise QueryError(f"Unmatched ')' at position {parser.position()} - "
                         'put the term in quotes to search for it literally', parser.position())
    return node


def parse_simple(query, field=None):
    """Parse plain search-box text: words, "phrases", -exclusions and * wildcards.

    Everything else is ordinary text, so this never reports a syntax error.
    Words made only of punctuation are ignored unless they are quoted. With
    `field`, every term is restricted to that field.
    """
    query = _clean(query)
    nodes = []
    i, n = 0, len(query)
    while i < n:
        if query[i].isspace():
            i += 1
            continue
        negate = query[i] == '-' and i + 1 < n and not query[i + 1].isspace()
        if negate:
            i += 1
        if query[i] == '"':
            text, i = _read_quoted(query, i, False, lenient=True)
            glob, keep = None, bool(text)
        else:
            start = i
            while i < n and not query[i].isspace():
                i += 1
            text = query[start:i]
            keep = any(ch.isalnum() for ch in text)
            glob = None
            if '*' in text:
                parts = []
                for piece in re.split(r'(\*+)', text):
                    if piece:
                        parts.append(ANY if piece[0] == '*' else piece)
                glob = tuple(parts)
        if not keep:
            continue
        node = ('term', Term(field, text, glob))
        nodes.append(('not', node) if negate else node)
    if not nodes:
        return None
    if len(nodes) > MAX_TERMS:
        raise QueryError(f'Too many search terms (maximum {MAX_TERMS})')
    return nodes[0] if len(nodes) == 1 else ('and', nodes)


# --------------------------------------------------------------------------
# Tree helpers
# --------------------------------------------------------------------------

def iter_terms(node):
    """Yield every Term in a parsed tree."""
    if node[0] == 'term':
        yield node[1]
    elif node[0] == 'not':
        yield from iter_terms(node[1])
    else:
        for child in node[1]:
            yield from iter_terms(child)


def normalize(node):
    """Flatten nested AND/OR nodes, drop double negations and one-child groups."""
    kind = node[0]
    if kind == 'term':
        return node
    if kind == 'not':
        inner = normalize(node[1])
        return inner[1] if inner[0] == 'not' else ('not', inner)
    children = []
    for child in node[1]:
        child = normalize(child)
        if child[0] == kind:
            children.extend(child[1])
        else:
            children.append(child)
    return children[0] if len(children) == 1 else (kind, children)


def conjoin(nodes):
    """AND together the given trees (None entries are skipped). None if nothing is left."""
    nodes = [node for node in nodes if node is not None]
    if not nodes:
        return None
    return normalize(('and', nodes)) if len(nodes) > 1 else normalize(nodes[0])


def normalize_fields(value):
    """Parse a comma-separated 'fields' parameter into a tuple of valid fields."""
    if not value:
        return DEFAULT_FIELDS
    wanted = {FIELD_ALIASES.get(f.strip().lower()) for f in value.split(',')}
    fields = tuple(f for f in FIELDS if f in wanted)
    return fields or DEFAULT_FIELDS


# --------------------------------------------------------------------------
# Serializer: tree -> query text
# --------------------------------------------------------------------------

def regex_escape(text):
    """Escape text for use inside a POSIX regular expression."""
    return re.sub(r'([.^$*+?()\[\]{}|\\])', r'\\\1', text)


def glob_to_regex(parts):
    return ''.join('.*' if part is ANY else '.' if part is ONE else regex_escape(part)
                   for part in parts)


def as_regex(term):
    """The regex-mode equivalent of a literal term (same field, closest meaning)."""
    if term.regex:
        return term
    whole = term.field in ('name', 'author', 'tags')
    if term.glob is not None:
        pattern = glob_to_regex(term.glob)
        if whole:
            pattern = f'^{pattern}$'
    elif term.field == 'tags':
        pattern = f'^{regex_escape(term.text.strip())}$'
    elif term.field == 'content' and term.text.isalnum():
        pattern = rf'\m{regex_escape(term.text)}\M'      # a whole word
    else:
        pattern = regex_escape(term.text)
    return Term(term.field, pattern, None, True)


def _bare_candidate(term):
    """The term's value written without quotes (may not be valid; the caller checks)."""
    if term.regex or term.glob is None:
        return term.text
    if not term.wildcards:
        return '=' + term.text
    out = []
    for index, part in enumerate(term.glob):
        if part is ANY:
            out.append('*')
        elif part is ONE:
            out.append('?')
        else:
            escaped = re.sub(r'([\\*?()"])', r'\\\1', part)
            if index == 0 and escaped[:1] in ('-', '!', '='):
                escaped = '\\' + escaped
            out.append(escaped)
    return ''.join(out)


def _quoted_candidate(term):
    if term.regex:
        return '"' + term.text.replace('"', '\\"') + '"'
    quoted = '"' + term.text.replace('\\', '\\\\').replace('"', '\\"') + '"'
    if term.glob is not None and not term.wildcards:
        return '=' + quoted
    return quoted


def _term_text(term):
    prefix = f'{FIELD_LABELS[term.field]}:' if term.field else ''
    quoted = prefix + _quoted_candidate(term)
    # Write the value the short way when that reads back as the same term.
    for candidate in (prefix + _bare_candidate(term), quoted):
        try:
            tokens = tokenize(candidate, term.regex)
        except QueryError:
            continue
        if len(tokens) == 1 and tokens[0][0] == 'TERM' and tokens[0][1] == term:
            return candidate
    return quoted


def to_text(node, regex=False):
    """Write a tree as query text that parse(..., regex) reads back as the same tree.

    With regex=True literal terms are converted to equivalent regular expressions.
    """
    kind = node[0]
    if kind == 'term':
        return _term_text(as_regex(node[1]) if regex else node[1])
    if kind == 'not':
        inner = to_text(node[1], regex)
        return '-' + (inner if node[1][0] == 'term' else f'({inner})')
    parts = []
    for child in node[1]:
        text = to_text(child, regex)
        if child[0] in ('and', 'or') and child[0] != kind:
            text = f'({text})'
        parts.append(text)
    return (' ' if kind == 'and' else ' OR ').join(parts)
