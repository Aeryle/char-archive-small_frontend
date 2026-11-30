"""Search query language for the character archive.

Turns a search string such as

    (elf OR fairy) AND tag:fantasy -name:alter "long ears"

into a parameterised SQL predicate for each source table.

Syntax
------
    term term          both terms must match (AND is implicit)
    a AND b, a OR b    boolean operators (case-insensitive; also & and |)
    NOT a, -a, !a      negation
    ( ... )            grouping
    "some phrase"      a term containing spaces/operators, matched literally
    field:term         restrict a term to one field: name, author, tag, content
    field:( ... )      restrict every term of a group, e.g. tag:(elf OR fairy)
    * and ?            wildcards in unquoted terms (any run of characters / one
                       character); the pattern must then match the whole name,
                       author or tag. In content it may match anywhere.

Terms without a field prefix are matched against the default fields chosen by
the caller. In regex mode every term is a case-insensitive POSIX regular
expression instead of literal/wildcard text.
"""

import json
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

MAX_QUERY_LENGTH = 2000
MAX_TERMS = 40
MAX_DEPTH = 20

# Wildcard markers inside Term.glob
ANY = object()   # '*'
ONE = object()   # '?'

_OPERATORS = {
    'and': 'AND', '&&': 'AND', '&': 'AND',
    'or': 'OR', '||': 'OR', '|': 'OR',
    'not': 'NOT',
}

# A field prefix only counts when a value follows it directly ("tag:elf").
_FIELD_RE = re.compile(r'([A-Za-z]+):(?=[^\s)])')


class QueryError(ValueError):
    """The search string could not be understood. The message is user-facing."""


@dataclass(frozen=True)
class Term:
    field: Optional[str]            # None -> use the caller's default fields
    text: str                       # literal text, or the regex source in regex mode
    glob: Optional[Tuple] = None    # str / ANY / ONE parts when wildcards are present


# --------------------------------------------------------------------------
# Tokenizer
# --------------------------------------------------------------------------

def _read_quoted(q, i, regex):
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
    raise QueryError(f'Missing closing quote for the term starting at position {start + 1}')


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

        if q[i] == '"':
            text, i = _read_quoted(q, i, regex)
            glob = None
        else:
            word_start = i
            text, glob, i = _read_bare(q, i, regex)
            if field is None:
                op = _OPERATORS.get(q[word_start:i].lower())
                if op:
                    tokens.append((op, None, start))
                    continue

        if not text:
            raise QueryError(f'Empty search term at position {start + 1}')
        tokens.append(('TERM', Term(field, text, glob), start))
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
                raise QueryError('Query is nested too deeply')
            open_pos = self.position()
            self.pos += 1
            if self.peek() == ')':
                raise QueryError(f'Empty parentheses at position {open_pos}')
            node = self.parse_or(depth + 1)
            if self.peek() != ')':
                raise QueryError(f"Missing ')' for the parenthesis opened at position {open_pos}")
            self.pos += 1
            return node
        if kind is None:
            raise QueryError('Query ends with an operator; a search term is expected after it')
        if kind == ')':
            raise QueryError(f"Unexpected ')' at position {self.position()}")
        raise QueryError(f'Expected a search term before {kind} at position {self.position()}')


def _apply_field(node, field):
    """Give every term of a group that has no field of its own the group's field."""
    if node[0] == 'term':
        term = node[1]
        return node if term.field else ('term', Term(field, term.text, term.glob))
    if node[0] == 'not':
        return ('not', _apply_field(node[1], field))
    return (node[0], [_apply_field(child, field) for child in node[1]])


def parse(query, regex=False):
    """Parse a search string into a tree, or None if it contains no terms."""
    query = (query or '').replace('\x00', '').strip()
    if len(query) > MAX_QUERY_LENGTH:
        raise QueryError(f'Query is too long (maximum {MAX_QUERY_LENGTH} characters)')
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
                         'put the term in quotes to search for it literally')
    return node


def iter_terms(node):
    """Yield every Term in a parsed tree."""
    if node[0] == 'term':
        yield node[1]
    elif node[0] == 'not':
        yield from iter_terms(node[1])
    else:
        for child in node[1]:
            yield from iter_terms(child)


def normalize_fields(value):
    """Parse a comma-separated 'fields' parameter into a tuple of valid fields."""
    if not value:
        return DEFAULT_FIELDS
    wanted = {FIELD_ALIASES.get(f.strip().lower()) for f in value.split(',')}
    fields = tuple(f for f in FIELDS if f in wanted)
    return fields or DEFAULT_FIELDS


# --------------------------------------------------------------------------
# SQL generation
# --------------------------------------------------------------------------
#
# Table columns are referenced through the alias "r". Card data lives in the
# large `definition` JSON column, under "data" (V2 cards) or at the top level
# (V1 cards). Reading that column is by far the most expensive part of a
# search, so a query that needs it reads it once per row through a LATERAL
# function scan and every term then works on that in-memory copy:
#
#     FROM <table> r
#     CROSS JOIN LATERAL COALESCE(r.definition->'data', r.definition) AS x(d)
#     CROSS JOIN LATERAL lower(concat_ws(...x.d fields...)) AS c(content)
#
# Conditions on plain columns are still applied to the table scan first, so
# cards are only read for rows that pass them, and because nothing here needs a
# subquery the scan can run on parallel workers.
#
# In the templates below "{d}" stands for the card's data object and "{c}" for
# its searchable text.

_D_INLINE = "COALESCE(r.definition->'data', r.definition)"

_CONTENT_KEYS = (
    'description', 'personality', 'scenario', 'first_mes', 'mes_example',
    'creator_notes', 'system_prompt', 'post_history_instructions',
    'alternate_greetings',
    # Legacy (pre-V1) field names
    'char_persona', 'world_scenario', 'char_greeting', 'example_dialogue',
)

# Tags as a jsonb value: normally an array of strings, occasionally a single
# comma-separated string. The casts keep this working for json and jsonb columns.
_TAGS = (
    "(CASE WHEN jsonb_typeof(({d}->'tags')::jsonb) = 'string'"
    " THEN to_jsonb(string_to_array({d}->>'tags', ','))"
    " ELSE ({d}->'tags')::jsonb END)"
)

_DESCRIPTION = "LEFT({d}->>'description', 150)"


def _source(table, id, author, name, tagline, name_search, author_search, content_extra=()):
    return {
        'table': table,
        'id': id, 'author': author, 'name': name, 'tagline': tagline,
        'search': {'name': name_search, 'author': author_search},
        'content_extra': content_extra,  # plain-text columns that count as content
    }


SOURCES = {
    'chub': _source(
        'chub_character_def',
        id='r.id::text', author='r.author', name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        name_search=('r.name',), author_search=('r.author',),
    ),
    'generic': _source(
        'generic_character_def',
        id='r.card_data_hash', author="''", name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, LEFT(r.tagline, 150), '')",
        name_search=('r.name',), author_search=(),
        content_extra=('r.tagline',),
    ),
    'booru': _source(
        'booru_character_def',
        id='r.id::text', author='r.author', name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        name_search=('r.name',), author_search=('r.author',),
    ),
    'webring': _source(
        'webring_character_def',
        id='r.card_data_hash', author='r.author', name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, LEFT(r.tagline, 150), '')",
        name_search=('r.name',), author_search=('r.author',),
        content_extra=('r.tagline',),
    ),
    'char_tavern': _source(
        'char_tavern_character_def',
        id='r.path', author="''", name='r.path',
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        # The path ("author/character") is the only name/author text on this table.
        name_search=('r.path',), author_search=('r.path',),
    ),
    # These two tables have no name column; the name only exists in the card.
    'risuai': _source(
        'risuai_character_def',
        id='r.id::text', author='r.author',
        name="COALESCE(NULLIF({d}->>'name', ''), r.author)",
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        name_search=("{d}->>'name'",), author_search=('r.author',),
    ),
    'nyaime': _source(
        'nyaime_character_def',
        id='r.id::text', author='r.author',
        name="COALESCE(NULLIF({d}->>'name', ''), r.author)",
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        name_search=("{d}->>'name'",), author_search=('r.author',),
    ),
}


def _like_escape(text):
    return text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _glob_to_like(parts):
    return ''.join('%' if part is ANY else '_' if part is ONE else _like_escape(part)
                   for part in parts)


def _regex_escape(text):
    return re.sub(r'([.^$*+?()\[\]{}|\\])', r'\\\1', text)


def _glob_to_regex(parts):
    return ''.join('.*' if part is ANY else '.' if part is ONE else _regex_escape(part)
                   for part in parts)


def _text_predicate(expr, term, regex):
    """Match a term against a short text column (name, author)."""
    if regex:
        return f"{expr} ~* %s", [term.text]
    if term.glob is not None:
        # A wildcard pattern has to match the whole value.
        return f"btrim({expr}) ILIKE %s", [_glob_to_like(term.glob)]
    return f"{expr} ILIKE %s", [f'%{_like_escape(term.text)}%']


def _content_predicate(term, regex):
    """Match a term anywhere in the card text ("{c}", already lower-cased unless regex)."""
    if regex:
        return "{c} ~* %s", [term.text]
    pattern = _glob_to_like(term.glob) if term.glob is not None else _like_escape(term.text)
    return "{c} LIKE lower(%s)", [f'%{pattern}%']


def _tag_predicate(term, regex):
    """Match a term against each of the card's tags (whole tag, case-insensitive).

    Tags are compared with surrounding whitespace ignored.
    """
    tags = _TAGS
    if regex:
        pattern = term.text
        # The user's ^ and $ should anchor to the trimmed tag, so strip whitespace
        # next to the quotes in the array's JSON text before matching.
        tags = f"regexp_replace({_TAGS}::text, '\\s*\"\\s*', '\"', 'g')::jsonb"
    elif term.glob is not None:
        pattern = r'^\s*' + _glob_to_regex(term.glob) + r'\s*$'
    else:
        pattern = r'^\s*' + _regex_escape(term.text.strip()) + r'\s*$'
    # jsonpath only takes the pattern as a literal, so it is embedded in the path
    # text; the path itself is still passed as a bound parameter.
    path = f'$[*] ? (@ like_regex {json.dumps(pattern, ensure_ascii=False)} flag "i")'
    return f"jsonb_path_exists({tags}, %s::jsonpath)", [path]


def _field_predicates(field, term, spec, regex):
    """Yield (sql, params) for one term against one field of one source."""
    if field == 'tags':
        yield _tag_predicate(term, regex)
    elif field == 'content':
        yield _content_predicate(term, regex)
    else:
        for expr in spec['search'][field]:
            yield _text_predicate(expr, term, regex)


def _compile(node, spec, fields, regex):
    """Compile a tree into (sql, params), leaving "{d}" and "{c}" as placeholders."""
    kind = node[0]
    if kind == 'term':
        term = node[1]
        parts = []
        for field in ((term.field,) if term.field else fields):
            parts.extend(_field_predicates(field, term, spec, regex))
        if not parts:
            return 'FALSE', []      # this source has nothing to match the term against
        if len(parts) == 1:
            return parts[0]
        return ('(' + ' OR '.join(sql for sql, _ in parts) + ')',
                [p for _, params in parts for p in params])
    if kind == 'not':
        sql, params = _compile(node[1], spec, fields, regex)
        # COALESCE: a NULL column does not match, so its negation does.
        return f"NOT COALESCE({sql}, FALSE)", params
    compiled = [_compile(child, spec, fields, regex) for child in node[1]]
    joiner = ' AND ' if kind == 'and' else ' OR '
    return ('(' + joiner.join(sql for sql, _ in compiled) + ')',
            [p for _, params in compiled for p in params])


def build_source_query(source, node, fields=DEFAULT_FIELDS, regex=False):
    """Build the SELECT for one source. Returns (sql, params)."""
    spec = SOURCES[source]
    where, params = _compile(node, spec, fields, regex)
    needs_content = '{c}' in where
    needs_data = needs_content or '{d}' in where

    select = (
        f"SELECT {spec['id']} AS id, {spec['author']} AS author, {spec['name']} AS name, "
        f"r.image_hash, r.added, '{source}'::text AS source, {spec['tagline']} AS tagline "
        f"FROM {spec['table']} r"
    )
    if not needs_data:
        # Only plain columns are searched: the card is read just for the rows shown.
        return f"{select} WHERE {where}".replace('{d}', _D_INLINE), params

    joins = f" CROSS JOIN LATERAL {_D_INLINE} AS x(d)"
    if needs_content:
        content = "concat_ws(E'\\n', " + ', '.join(
            [f"x.d->>'{key}'" for key in _CONTENT_KEYS] + list(spec['content_extra'])) + ")"
        if not regex:
            # Lower-case once per row instead of once per term. Byte-wise ("C")
            # lower-casing is several times faster and gives the same matches
            # whenever the search terms themselves are plain ASCII.
            ascii_only = all(term.text.isascii() for term in iter_terms(node))
            content = f"lower({content}" + (' COLLATE "C")' if ascii_only else ')')
        joins += f" CROSS JOIN LATERAL {content} AS c(content)"
    sql = f"{select}{joins} WHERE {where}".replace('{d}', 'x.d').replace('{c}', 'c.content')
    return sql, params


def build_search_query(node, sources, fields=DEFAULT_FIELDS, regex=False):
    """Build the UNION ALL over the given sources. Returns (sql, params)."""
    parts, params = [], []
    for source in sources:
        sql, source_params = build_source_query(source, node, fields, regex)
        parts.append(sql)
        params.extend(source_params)
    return ' UNION ALL '.join(parts), params
