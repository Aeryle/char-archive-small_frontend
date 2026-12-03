"""Search index layout and SQL generation for the character archive.

The index (built by build_search_index.py) is one table, INDEX_TABLE, with one
row per card:

    k            bigint key; ORDER BY k DESC is newest first
    source, id, name, author, author_search, image_hash, added, tagline
    tags_arr     text[] of lower-cased tags
    content      lower-cased card text (stored out of line)
    lexemes      tsvector: every word of the card text, every CJK character,
                 and the filter entries t=<tag>, s=<source>, a=<author>
    popularity, tokens, nsfw

How a search runs
-----------------
Card text and `lexemes` are big, out-of-line values. Reading them for many rows
is what makes a search slow, so they are never used as a filter on rows:

1. The query tree is cut into leaves, each answered by one index:
   * conditions on name / author / tags -> one ordinary scan over inline columns;
   * content words (plus tag / exact-author conditions next to them and the
     source filter) -> one tsquery per group, answered by the GIN index on
     `lexemes` through the WORDS_FUNCTION database function, whose own
     settings force that index.
2. Every leaf scan emits (k, bit). One GROUP BY k ORs the bits together and the
   query tree is evaluated over that mask.
3. Conditions that need the text itself (phrases, substrings, regexes) are
   "checks". They are evaluated in a second stage, only for the cards the mask
   could not decide, and only up to a limit.
"""

import re
from dataclasses import dataclass
from typing import List, Optional

from search_query import ANY, DEFAULT_FIELDS, ONE, QueryError, Term, normalize

INDEX_TABLE = 'card_search_index'
TAGS_TABLE = 'card_search_tags'
AUTHORS_TABLE = 'card_search_authors'
NORM_FUNCTION = 'card_search_norm'
WORDS_FUNCTION = 'card_search_words'
# Stored in the table's comment (as JSON). Bump when the layout or contents
# change so an index built by older code is ignored until it is rebuilt.
INDEX_VERSION = 3

SORTS = ('best', 'new', 'old', 'name', 'popular')
# Leaf scans are told apart by one bit each in a bigint mask.
MAX_LEAVES = 62
# Only this much of a card's text is split into words (tsvector size limit).
WORD_INDEX_CHARS = 200000
MAX_TAG_LENGTH = 100


# --------------------------------------------------------------------------
# Index layout
# --------------------------------------------------------------------------

# Card data: under "data" for V2 cards, at the top level for V1 cards.
_D = "COALESCE(r.definition->'data', r.definition)"

_CONTENT_KEYS = (
    'description', 'personality', 'scenario', 'first_mes', 'mes_example',
    'creator_notes', 'system_prompt', 'post_history_instructions',
)
# Legacy (pre-V1) field names
_LEGACY_CONTENT_KEYS = ('char_persona', 'world_scenario', 'char_greeting', 'example_dialogue')

# Alternate greetings as text, one per line (normally an array of strings).
_GREETINGS = (
    "CASE WHEN jsonb_typeof((x.d->'alternate_greetings')::jsonb) = 'array'"
    " THEN (SELECT string_agg(g.t, E'\\n')"
    " FROM jsonb_array_elements_text((x.d->'alternate_greetings')::jsonb) AS g(t))"
    " ELSE x.d->>'alternate_greetings' END"
)

# The card's own tags as a jsonb array. Normally an array of strings,
# occasionally one comma-separated string. The casts keep this working for
# json and jsonb columns.
_CARD_TAGS = (
    "CASE jsonb_typeof((x.d->'tags')::jsonb)"
    " WHEN 'array' THEN (x.d->'tags')::jsonb"
    " WHEN 'string' THEN to_jsonb(string_to_array(x.d->>'tags', ','))"
    " ELSE '[]'::jsonb END"
)


def _tags_array(more=()):
    """Tags as an array: lower-cased, trimmed, without duplicates.

    The card's own tags come first, then those of `more` (jsonb arrays or NULL):
    the tags the site lists for the card, which the card itself often lacks.
    """
    tags = ' || '.join([f'({_CARD_TAGS})'] + [f"COALESCE({expr}, '[]'::jsonb)" for expr in more])
    return (
        "SELECT array_agg(s.tag ORDER BY s.ord) AS tags FROM ("
        "SELECT lower(btrim(translate(e.v #>> '{}', E'\\r\\n\\t', '   '))) AS tag, min(e.ord) AS ord"
        f" FROM jsonb_array_elements({tags}) WITH ORDINALITY AS e(v, ord)"
        " WHERE jsonb_typeof(e.v) = 'string' GROUP BY 1) s"
        f" WHERE s.tag <> '' AND char_length(s.tag) <= {MAX_TAG_LENGTH}"
    )


def _json_count(expr, cast, high):
    """A JSON number as a non-negative whole number of type `cast`; NULL for anything else."""
    return (
        f"CASE WHEN jsonb_typeof(({expr})::jsonb) = 'number'"
        f" THEN LEAST(GREATEST(round((({expr})::jsonb #>> '{{}}')::numeric), 0), {high})::{cast} END"
    )


def _json_flag(expr):
    """A JSON boolean; NULL for anything else."""
    return (f"CASE WHEN jsonb_typeof(({expr})::jsonb) = 'boolean'"
            f" THEN (({expr})::jsonb #>> '{{}}')::boolean END")


_DESCRIPTION = "LEFT(x.d->>'description', 150)"
_CREATOR = "NULLIF(btrim(x.d->>'creator'), '')"
_CARD_NAME = "NULLIF(btrim(x.d->>'name'), '')"
# Character Tavern paths are "author/character".
_PATH_AUTHOR = "CASE WHEN strpos(r.path, '/') > 1 THEN split_part(r.path, '/', 1) END"

# The archive counted every card's tokens when it stored it (all card tables).
_TOKENS = _json_count("(r.metadata)::jsonb->'totalTokens'", 'integer', 2147483647)
# Not filled yet: it has to be derived from metadata.safety and the sites' own flags.
_NSFW = 'NULL::boolean'


def _site(table, key, popularity, tags, nsfw=None):
    """What the site itself recorded about a card: one row per card (table alias: s)."""
    return {
        'table': table, 'key': key,
        'popularity': popularity,   # JSON number: the site's download counter
        'tags': tags,               # JSON array: the tags the site lists
        'nsfw': nsfw,               # JSON boolean: the site's own flag, if it has one
    }


def _source(table, key, author, name, tagline, author_search, content_extra=(), tags=None, site=None):
    return {
        'table': table,
        # The column that is the same in every stored version of a card.
        'key': key, 'id': f'{key}::text',
        # Shown in results. The name is also what name: terms search.
        'author': author, 'name': name, 'tagline': tagline,
        'author_search': author_search,  # what author: terms search (may be NULL)
        'content_extra': content_extra,  # plain-text columns that count as content
        'tags': tags,                    # further tags (jsonb array) stored beside the card
        'site': site,
    }


SOURCES = {
    'chub': _source(
        'chub_character_def', key='r.id', author='r.author', name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        author_search='r.author',
        site=_site('chub_character', 's.id', popularity="s.data->'starCount'", tags="s.data->'topics'",
                   nsfw="s.data->'nsfw_image'"),
    ),
    # No author column: fall back to the creator named in the card.
    'generic': _source(
        'generic_character_def', key='r.card_data_hash', author=f"COALESCE({_CREATOR}, '')", name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, LEFT(r.tagline, 150), '')",
        author_search=_CREATOR,
        content_extra=('r.tagline',),
    ),
    'booru': _source(
        'booru_character_def', key='r.id', author='r.author', name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        author_search='r.author',
        tags='to_jsonb(r.tags)',
    ),
    'webring': _source(
        'webring_character_def', key='r.card_data_hash', author='r.author', name='r.name',
        tagline=f"COALESCE({_DESCRIPTION}, LEFT(r.tagline, 150), '')",
        author_search='r.author',
        content_extra=('r.tagline',),
    ),
    'char_tavern': _source(
        'char_tavern_character_def', key='r.path',
        author=f"COALESCE(NULLIF(btrim(r.author), ''), {_PATH_AUTHOR}, '')",
        name=f"COALESCE(NULLIF(btrim(r.name), ''), {_CARD_NAME}, r.path)",
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        author_search=f"COALESCE(NULLIF(btrim(r.author), ''), {_PATH_AUTHOR})",
        site=_site('char_tavern_character', 's.path', popularity="s.data->'downloads'", tags="s.data->'tags'",
                   nsfw="s.data->'isNSFW'"),
    ),
    'risuai': _source(
        'risuai_character_def', key='r.id', author='r.author',
        name=f"COALESCE(NULLIF(btrim(r.name), ''), {_CARD_NAME}, r.author)",
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        author_search='r.author',
        site=_site('risuai_character', 's.id', popularity="s.node->'download'", tags="s.node->'tags'"),
    ),
    'nyaime': _source(
        'nyaime_character_def', key='r.id', author='r.author',
        name=f"COALESCE(NULLIF(btrim(r.name), ''), {_CARD_NAME}, r.author)",
        tagline=f"COALESCE({_DESCRIPTION}, '')",
        author_search='r.author',
        site=_site('nyaime_character', 's.id', popularity="s.node->'downloads'", tags="s.node->'tags'"),
    ),
}

# Columns kept inline in the heap. Card text, its lexemes and the tagline are
# the only values allowed to be pushed out of line.
INLINE_COLUMNS = ('source', 'id', 'name', 'author', 'author_search', 'image_hash', 'tags_arr', 'filler')
# Rows shorter than about 2 kB are never pushed out of line by PostgreSQL, so
# their text would stay inline and make every scan of the table wider. A
# compressible filler lifts those rows over the threshold; once the big values
# have moved out it compresses to a few bytes.
FILLER = "CASE WHEN octet_length(b.content) < 2200 THEN repeat(' ', 2200) END"
NO_FILLER = 'NULL::text'

# Newest first = ORDER BY k DESC: seconds since 1970 in the high bits, a
# sequence number in the low 30. Integer arithmetic throughout; NULL and
# out-of-range dates are clamped.
_KEY = (
    "((LEAST(GREATEST(floor(COALESCE(extract(epoch FROM b.added::timestamptz), 0)), 0), 4294967295)"
    "::bigint << 30) | {serial})"
)


def author_key(expr):
    """How authors are compared for an exact match (also the index expression)."""
    return f"left(lower(btrim({expr})), 200)"


def _content_expr(spec):
    """All of a card's searchable text as one lower-cased string (uses x.d)."""
    parts = [f"x.d->>'{key}'" for key in _CONTENT_KEYS] + [_GREETINGS]
    parts += [f"x.d->>'{key}'" for key in _LEGACY_CONTENT_KEYS] + list(spec['content_extra'])
    return "lower(concat_ws(E'\\n', " + ', '.join(parts) + "))"


def _lexemes_expr(norm):
    words = f"left(b.content, {WORD_INDEX_CHARS})"
    words = f'{norm}({words})' if norm else norm_expression(words)
    return (
        f"(strip(to_tsvector('simple', {words}))"
        " || array_to_tsvector(ARRAY['s=' || b.source]"
        " || CASE WHEN btrim(b.author) <> ''"
        f" THEN ARRAY['a=' || {author_key('b.author')}] ELSE '{{}}'::text[] END"
        " || ARRAY(SELECT 't=' || tg FROM unnest(b.tags_arr) AS tg)))"
    )


def site_rows_query(source, where=''):
    """SELECT with one row per card from the site's own table (alias: s).

    Columns: key, popularity, tags, nsfw and the site's name for the card.
    """
    site = SOURCES[source]['site']
    return (
        f"SELECT DISTINCT ON ({site['key']}) {site['key']} AS key, "
        f"{_json_count(site['popularity'], 'double precision', '1e15')} AS popularity, "
        f"CASE WHEN jsonb_typeof(({site['tags']})::jsonb) = 'array' THEN ({site['tags']})::jsonb END AS tags, "
        f"{_json_flag(site['nsfw']) if site['nsfw'] else 'NULL::boolean'} AS nsfw, s.name AS name "
        f"FROM {site['table']} s{where} ORDER BY {site['key']}, s.updated DESC NULLS LAST"
    )


def versions_query(source, newest=True):
    """SELECT returning one row: which rows of a card table to index.

    `tids` are their ctids as text, in table order; `total` is the number of
    rows in the table. With `newest`, only the last stored version of every
    card is picked: the one the details view shows.
    """
    spec = SOURCES[source]
    if newest:
        rows = (f"SELECT DISTINCT ON ({spec['key']}) r.ctid AS tid, count(*) OVER () AS total"
                f" FROM {spec['table']} r ORDER BY {spec['key']}, r.added DESC NULLS LAST, r.ctid DESC")
    else:
        rows = f"SELECT r.ctid AS tid, count(*) OVER () AS total FROM {spec['table']} r"
    return f"SELECT array_agg(p.tid::text ORDER BY p.tid) AS tids, max(p.total) AS total FROM ({rows}) p"


def card_facts_query(source, where=''):
    """SELECT of what the card rows say before anything is merged in (for the dry run)."""
    spec = SOURCES[source]
    return (
        f"SELECT {spec['id']} AS id, r.name AS table_name, {_CARD_NAME} AS card_name, "
        f"jsonb_array_length({_CARD_TAGS}) AS card_tags, left((r.metadata)::text, 700) AS metadata "
        f"FROM {spec['table']} r CROSS JOIN LATERAL {_D} AS x(d){where}"
    )


def index_rows_query(source, where='', norm=NORM_FUNCTION, sequence='card_search_seq', filler=True, site=None):
    """SELECT producing one source's index rows (source table alias: r).

    `where` is appended to the scan of the source table, e.g. ' WHERE r.ctid = ...'.
    `site` is the relation with the source's site rows (see site_rows_query): a
    table name or a parenthesised query; without it popularity stays empty and
    only the card's own tags are indexed. `norm=None` writes the text
    normalisation out instead of calling the database function, and
    `sequence=None` leaves the keys unnumbered: both for rehearsing the build
    in a read-only session.
    """
    spec = SOURCES[source]
    author_search = spec['author_search'] or 'NULL::text'
    more_tags = [expr for expr in (spec['tags'], 'e.tags' if site else None) if expr]
    serial = f"nextval('{sequence}')" if sequence else '0'
    inner = (
        f"SELECT '{source}'::text AS source, {spec['id']} AS id, btrim({spec['name']}) AS name, "
        f"{spec['author']} AS author, btrim({author_search}) AS author_search, "
        f"r.image_hash, r.added, {spec['tagline']} AS tagline, t.tags AS tags_arr, c.content, "
        f"{'e.popularity' if site else 'NULL::double precision'} AS popularity, "
        f"{_TOKENS} AS tokens, {_NSFW} AS nsfw "
        f"FROM {spec['table']} r "
        + (f"LEFT JOIN {site} e ON e.key = {spec['key']} " if site else '')
        + f"CROSS JOIN LATERAL {_D} AS x(d) "
        f"CROSS JOIN LATERAL {_content_expr(spec)} AS c(content) "
        f"CROSS JOIN LATERAL ({_tags_array(more_tags)}) AS t{where}"
    )
    return (
        f"SELECT {_KEY.format(serial=serial)} AS k, b.source, b.id, b.name, b.author, "
        "b.author_search, b.image_hash, b.added, b.tagline, b.tags_arr, b.content, "
        f"{_lexemes_expr(norm)} AS lexemes, b.popularity, b.tokens, b.nsfw, "
        f"{FILLER if filler else NO_FILLER} AS filler "
        f"FROM ({inner}) b"
    )


# Characters that separate words: ASCII and Latin-1 punctuation, general
# punctuation and symbols, CJK and full-width punctuation, emoji.
_SEPARATORS = (
    r'\u0001-/:-@[-`{-©«-´¶-¹»-¿'
    r'×÷ -⯿　-〿︀-﹯﻿＀-／：-＠'
    r'［-｀｛-･￰-￿\U0001f000-\U0001faff'
)
# Scripts written without spaces between words: every character is indexed on
# its own (Thai, Lao, Tibetan, Myanmar, Khmer, Hangul, Kana, Han).
_UNSPACED = (
    r'฀-๿຀-໿ༀ-࿿က-႟ក-៿ᄀ-ᇿ㄰-㆏'
    r'가-힯぀-ヿㇰ-ㇿｦ-ﾟ㐀-䶿一-鿿豈-﫿'
    r'\U00020000-\U0003134f'
)
# Dropped before splitting: embedded data: URIs and long runs that are never words.
_JUNK = r'data:[a-z0-9.+/-]{1,80};base64,[a-z0-9+/=]+|[a-z0-9]{50,}'


def norm_expression(text):
    """SQL expression normalising `text` for the word index (see norm_function_sql)."""
    # Three separate passes on purpose: as one alternation the first two are
    # about fifty times slower in PostgreSQL's regex engine.
    return (
        "regexp_replace(regexp_replace(regexp_replace("
        f"lower({text}), '{_JUNK}', ' ', 'g'), '[{_SEPARATORS}]+', ' ', 'g'), '([{_UNSPACED}])', ' \\1 ', 'g')"
    )


def norm_function_sql(name=NORM_FUNCTION):
    """CREATE FUNCTION for the text normaliser shared by indexing and querying.

    Lower-cases, turns everything that is not part of a word into a space and
    puts spaces around every character of scripts written without them, so the
    text-search parser only ever sees plain words.
    """
    return (f"CREATE FUNCTION {name}(t text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$\n"
            f"  SELECT {norm_expression('t')}\n$f$")


def words_function_sql(name=WORDS_FUNCTION, table=INDEX_TABLE):
    """CREATE FUNCTION for the lexeme-index leaf scans.

    Returns (k, bit) for every card matching each tsquery. The function's own
    settings force the GIN index (the planner otherwise prefers a sequential
    scan for common words, which would read every card's lexemes) and keep the
    bitmap exact, without affecting the rest of the statement.
    """
    return (
        f"CREATE FUNCTION {name}(qs tsquery[], bits bigint[], tokens_min integer, tokens_max integer,"
        " nsfw_mode integer)\n"
        "RETURNS TABLE (k bigint, b bigint) LANGUAGE plpgsql STABLE\n"
        "SET enable_seqscan = off SET jit = off SET work_mem = '32MB'"
        " SET max_parallel_workers_per_gather = 0\n"
        "AS $f$\n"
        "DECLARE\n"
        "    q tsquery;\n"
        "    bit bigint;\n"
        "BEGIN\n"
        "    FOR i IN 1 .. COALESCE(array_length(qs, 1), 0) LOOP\n"
        "        q := qs[i];\n"
        "        bit := bits[i];\n"
        "        RETURN QUERY\n"
        f"            SELECT r.k, bit FROM {table} r\n"
        "            WHERE r.lexemes @@ q\n"
        "              AND (tokens_min IS NULL OR r.tokens >= tokens_min)\n"
        "              AND (tokens_max IS NULL OR r.tokens <= tokens_max)\n"
        "              AND (nsfw_mode = 0 OR (nsfw_mode = 1 AND r.nsfw IS NOT TRUE)\n"
        "                   OR (nsfw_mode = 2 AND r.nsfw IS TRUE));\n"
        "    END LOOP;\n"
        "END\n"
        "$f$"
    )


# --------------------------------------------------------------------------
# Small SQL pieces
# --------------------------------------------------------------------------

def _like_escape(text):
    return text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _glob_to_like(parts):
    return ''.join('%' if part is ANY else '_' if part is ONE else _like_escape(part)
                   for part in parts)


def _clean_tag(text):
    return re.sub(r'[\r\n\t]', ' ', text)


# A literal this long is rare enough for the trigram index to narrow a search down well.
SELECTIVE_LITERAL = 5


def _selective_glob(parts):
    """Does a wildcard pattern contain a literal the substring index can find quickly?"""
    return any(isinstance(part, str) and len(part) >= SELECTIVE_LITERAL
               and re.search(r'[^\W_]{3}', part) for part in parts)


def _selective_regex(pattern):
    """The same for a regular expression: a required run of letters / digits."""
    bare = re.sub(r'\\.|\[[^\]]*\]', ' ', pattern)      # escapes and character classes
    if '|' in bare:
        return False
    for run in re.finditer(r'[A-Za-z0-9]+', bare):
        length = len(run.group())
        if bare[run.end():run.end() + 1] in ('*', '?', '{'):
            length -= 1                                    # the last character is optional
        if length >= SELECTIVE_LITERAL:
            return True
    return False


def _lexeme(prefix, value_sql):
    """tsquery for one filter entry such as t=<tag>, whatever characters it contains."""
    return f"(array_to_tsvector(ARRAY['{prefix}=' || {value_sql}])::text)::tsquery"


_WORDS_TSQ = f"plainto_tsquery('simple', {NORM_FUNCTION}(%s))"
_PREFIX_TSQ = f"(plainto_tsquery('simple', {NORM_FUNCTION}(%s))::text || ':*')::tsquery"
_TAG_TSQ = _lexeme('t', 'lower(btrim(%s))')
_TAG_PREFIX_TSQ = "(array_to_tsvector(ARRAY['t=' || lower(ltrim(%s))])::text || ':*')::tsquery"
_AUTHOR_TSQ = _lexeme('a', author_key('%s'))
_SOURCE_TSQ = _lexeme('s', '%s')


@dataclass
class RowFilter:
    """Conditions on plain columns that apply to every result."""
    sources: Optional[List[str]] = None      # None = every source
    tokens_min: Optional[int] = None
    tokens_max: Optional[int] = None
    nsfw: Optional[str] = None               # 'hide' or 'only'

    def inline(self, alias='r'):
        """(sql, params) to append to a WHERE clause over the index table."""
        sql, params = [], []
        if self.sources is not None:
            sql.append(f'{alias}.source = ANY(%s)')
            params.append(list(self.sources))
        if self.tokens_min is not None:
            sql.append(f'{alias}.tokens >= %s')
            params.append(self.tokens_min)
        if self.tokens_max is not None:
            sql.append(f'{alias}.tokens <= %s')
            params.append(self.tokens_max)
        if self.nsfw == 'hide':
            sql.append(f'{alias}.nsfw IS NOT TRUE')
        elif self.nsfw == 'only':
            sql.append(f'{alias}.nsfw IS TRUE')
        return ''.join(' AND ' + part for part in sql), params

    def source_tsquery(self):
        """(sql, params) of a tsquery matching the selected sources, or None."""
        if self.sources is None:
            return None
        if not self.sources:
            return "''::tsquery", []
        return '(' + ' || '.join([_SOURCE_TSQ] * len(self.sources)) + ')', list(self.sources)

    def function_args(self):
        return [self.tokens_min, self.tokens_max, {'hide': 1, 'only': 2}.get(self.nsfw, 0)]


# --------------------------------------------------------------------------
# Conditions on inline columns (name, author, tags)
# --------------------------------------------------------------------------

def _is_exact(term):
    return term.glob is not None and not term.wildcards and not term.regex


def _is_tag_prefix(term):
    glob = term.glob
    return (not term.regex and glob is not None and len(glob) == 2
            and isinstance(glob[0], str) and glob[0].strip() != '' and glob[1] is ANY)


def _text_predicate(expr, term):
    """Match a term against a short text value (name, author)."""
    if term.regex:
        return f"{expr} ~* %s", [term.text]
    if term.glob is not None:
        # A pattern has to match the whole value.
        return f"{expr} ILIKE %s", [_glob_to_like(term.glob)]
    return f"{expr} ILIKE %s", [f'%{_like_escape(term.text)}%']


def _tag_predicate(term):
    """Match a term against the card's tags. A tag is always matched as a whole."""
    if term.regex:
        return (f"r.tags_arr && ARRAY(SELECT v.tag FROM {TAGS_TABLE} v WHERE v.tag ~* %s)",
                [term.text])
    if term.wildcards:
        if all(part is ANY for part in term.glob):
            return "r.tags_arr IS NOT NULL", []          # tag:* = has any tag
        return (f"r.tags_arr && ARRAY(SELECT v.tag FROM {TAGS_TABLE} v WHERE v.tag LIKE lower(%s))",
                [_glob_to_like(tuple(_clean_tag(p) if isinstance(p, str) else p for p in term.glob))])
    return "r.tags_arr @> ARRAY[lower(btrim(%s))]", [_clean_tag(term.text)]


def _inline_term(term):
    if term.field == 'name':
        return _text_predicate('r.name', term)
    if term.field == 'author':
        if _is_exact(term):
            return f"{author_key('r.author')} = {author_key('%s')}", [term.text]
        return _text_predicate('r.author_search', term)
    if term.field == 'tags':
        return _tag_predicate(term)
    raise ValueError(f'not an inline field: {term.field}')


def _inline_sql(node):
    """Compile a tree of name / author / tag terms into one boolean expression."""
    kind = node[0]
    if kind in ('I', 'D', 'term'):
        return _inline_term(node[1])
    if kind == 'not':
        sql, params = _inline_sql(node[1])
        # COALESCE: a NULL column does not match, so its negation does.
        return f"NOT COALESCE({sql}, FALSE)", params
    compiled = [_inline_sql(child) for child in node[1]]
    joiner = ' AND ' if kind == 'and' else ' OR '
    return ('(' + joiner.join(sql for sql, _ in compiled) + ')',
            [p for _, params in compiled for p in params])


# --------------------------------------------------------------------------
# Query tree -> leaves, checks and a formula over them
# --------------------------------------------------------------------------

def resolve_fields(node, fields=DEFAULT_FIELDS):
    """Give every field-less term the default fields (as an OR over them)."""
    kind = node[0]
    if kind == 'term':
        term = node[1]
        if term.field:
            return node
        parts = [('term', Term(field, term.text, term.glob, term.regex)) for field in fields]
        return parts[0] if len(parts) == 1 else ('or', parts)
    if kind == 'not':
        return ('not', resolve_fields(node[1], fields))
    return (kind, [resolve_fields(child, fields) for child in node[1]])


def _terms(node):
    if node[0] == 'term':
        yield node[1]
    elif node[0] == 'not':
        yield from _terms(node[1])
    else:
        for child in node[1]:
            yield from _terms(child)


def _probe(term):
    """The text whose word structure decides how a content term is answered."""
    if term.field != 'content' or term.regex:
        return None
    if term.wildcards:
        glob = term.glob
        if len(glob) == 2 and isinstance(glob[0], str) and glob[1] is ANY:
            return glob[0]
        return None
    return term.text


def content_probes(tree, fields=DEFAULT_FIELDS):
    """Texts of the tree's content terms that PostgreSQL has to classify first."""
    if tree is None:
        return []
    probes = {_probe(term) for term in _terms(resolve_fields(tree, fields))}
    return sorted(p for p in probes if p is not None)


def classify_query(probes):
    """(sql, params) returning, per probe and in order, how the index sees it.

    words: 0 = no word in it, 1 = one word, more = several words.
    pure:  the text is nothing but its words (no punctuation, no CJK).
    """
    return (
        "SELECT CASE WHEN q::text = '' THEN 0 ELSE (numnode(q) + 1) / 2 END AS words,"
        f" btrim({NORM_FUNCTION}(u.t)) = lower(btrim(u.t)) AS pure"
        " FROM unnest(%s::text[]) WITH ORDINALITY AS u(t, ord)"
        f" CROSS JOIN LATERAL plainto_tsquery('simple', {NORM_FUNCTION}(u.t)) AS q"
        " ORDER BY u.ord",
        [list(probes)],
    )


def _nnf(node, negate=False):
    """Push negations down to the atoms."""
    kind = node[0]
    if kind == 'not':
        return _nnf(node[1], not negate)
    if kind in ('and', 'or'):
        if negate:
            kind = 'or' if kind == 'and' else 'and'
        return (kind, [_nnf(child, negate) for child in node[1]])
    return ('not', node) if negate else node


def _flatten(node):
    kind = node[0]
    if kind not in ('and', 'or'):
        return node
    children = []
    for child in node[1]:
        child = _flatten(child)
        if child[0] == kind:
            children.extend(child[1])
        else:
            children.append(child)
    return children[0] if len(children) == 1 else (kind, children)


def _atom(node):
    return node[1] if node[0] == 'not' else node


def _only(node, kinds):
    """True when every atom of the subtree is one of the given kinds."""
    if node[0] in ('and', 'or'):
        return all(_only(child, kinds) for child in node[1])
    return _atom(node)[0] in kinds


def _contains(node, kind):
    if node[0] in ('and', 'or'):
        return any(_contains(child, kind) for child in node[1])
    return _atom(node)[0] == kind


class _Planner:
    """Cuts a query tree into leaf scans and checks, and builds the formula over them.

    Atoms of the expanded tree:
        ('I', term)   name / author / tag condition, answered from inline columns
        ('D', term)   exact tag, tag prefix or exact author: inline columns or a lexeme
        ('X', n)      words that must be in the lexeme index (self.words[n])
        ('C', n)      a check on the card text (self.checks[n])
    Formula nodes: ('bit', i), ('chk', n), ('not', bit or chk), ('and' | 'or', [...]).
    """

    def __init__(self, tree, fields, classes, promote=False, substring_index=True):
        self.classes = classes or {}
        # False: check substring / regex terms card by card after the other conditions;
        # True: give those the substring index can find quickly their own scan; 'all': every one.
        self.promote = promote
        self.substring_index = substring_index
        self.words = []        # (tsquery sql, params) of every X atom
        self.checks = []       # {'sql', 'params', 'guard'} of every C atom
        self.word_bit = {}     # X atom -> bit of the leaf that answers it
        self.leaves = []       # ('inline' | 'words' | 'scan', sql, params), index = bit
        self.leaf_nodes = []   # the atoms each leaf answers (for tests and debugging)
        self.used_checks = False

        self.expanded = self._expand(resolve_fields(tree, fields))
        self.can_promote = any(check['selective'] for check in self.checks)
        self.unguarded = any(check['guard'] is None for check in self.checks)
        self.formula = self._formula(_flatten(_nnf(self.expanded)))
        if len(self.leaves) > MAX_LEAVES:
            raise QueryError(
                'This search has too many separate conditions. Use fewer words, or search the '
                'card text with content:(...) instead of selecting Content.')
        # A card that no leaf returns still matches when the formula holds with every bit off.
        self.universe = self._evaluate(self.formula)

    # ---- expansion ---------------------------------------------------------

    def _expand(self, node):
        kind = node[0]
        if kind == 'not':
            return ('not', self._expand(node[1]))
        if kind in ('and', 'or'):
            return (kind, [self._expand(child) for child in node[1]])
        term = node[1]
        if term.field == 'content':
            return self._expand_content(term)
        if term.field == 'tags' and not term.regex and (not term.wildcards or _is_tag_prefix(term)):
            return ('D', term)
        if term.field == 'author' and _is_exact(term):
            return ('D', term)
        return ('I', term)

    def _word_atom(self, sql, text):
        self.words.append((sql, [text]))
        return ('X', len(self.words) - 1)

    def _check_atom(self, sql, param, guard=None, selective=False):
        self.checks.append({'sql': sql, 'params': [param], 'guard': guard,
                            'selective': selective and self.substring_index})
        return ('C', len(self.checks) - 1)

    def _expand_content(self, term):
        if term.regex:
            return self._check_atom('{c} ~* %s', term.text, selective=_selective_regex(term.text))
        if term.wildcards:
            glob = term.glob
            if len(glob) == 2 and isinstance(glob[0], str) and glob[1] is ANY:
                words, pure = self.classes[glob[0]]
                if words == 1 and pure:
                    return self._word_atom(_PREFIX_TSQ, glob[0])        # word*
            # Anywhere in the text: the pattern's own leading / trailing * add nothing.
            core = list(glob)
            while core and core[0] is ANY:
                core.pop(0)
            while core and core[-1] is ANY:
                core.pop()
            return self._check_atom('{c} LIKE lower(%s)', f'%{_glob_to_like(core)}%',
                                    selective=_selective_glob(core))
        words, pure = self.classes[term.text]
        like = f'%{_like_escape(term.text)}%'
        if words == 0:
            return self._check_atom('{c} LIKE lower(%s)', like)
        atom = self._word_atom(_WORDS_TSQ, term.text)
        if words == 1 and pure:
            return atom                                                 # a whole word
        # A phrase or punctuated term: all of its words, then the exact text.
        return ('and', [atom, self._check_atom('{c} LIKE lower(%s)', like, guard=atom[1])])

    # ---- leaves ------------------------------------------------------------

    def _leaf(self, kind, node, sql, params):
        self.leaves.append((kind, sql, params))
        self.leaf_nodes.append(node)
        return ('bit', len(self.leaves) - 1)

    def _tsquery(self, node):
        """(sql, params, positive) of a subtree of X / D atoms as one tsquery.

        positive: the query cannot match a card without finding at least one
        lexeme, i.e. the GIN index can drive it.
        """
        kind = node[0]
        if kind == 'X':
            sql, params = self.words[node[1]]
            return sql, list(params), True
        if kind == 'D':
            term = node[1]
            if term.field == 'author':
                return _AUTHOR_TSQ, [term.text], True
            if _is_tag_prefix(term):
                return _TAG_PREFIX_TSQ, [_clean_tag(term.glob[0])], True
            return _TAG_TSQ, [_clean_tag(term.text)], True
        if kind == 'not':
            sql, params, _ = self._tsquery(node[1])
            return f'!!({sql})', params, False
        parts = [self._tsquery(child) for child in node[1]]
        joiner = ' && ' if kind == 'and' else ' || '
        positive = any(p[2] for p in parts) if kind == 'and' else all(p[2] for p in parts)
        return ('(' + joiner.join(p[0] for p in parts) + ')',
                [value for p in parts for value in p[1]], positive)

    def _word_atoms(self, node):
        if node[0] in ('and', 'or'):
            for child in node[1]:
                yield from self._word_atoms(child)
        elif _atom(node)[0] == 'X':
            yield _atom(node)[1]

    def _words_leaf(self, node):
        """Formula for a subtree of X / D atoms, merged into as few tsqueries as possible."""
        sql, params, positive = self._tsquery(node)
        if positive:
            bit = self._leaf('words', node, sql, params)
            for index in self._word_atoms(node):
                self.word_bit[index] = bit[1]
            return bit
        if node[0] == 'not':
            return ('not', self._words_leaf(node[1]))
        return (node[0], [self._words_leaf(child) for child in node[1]])

    def _formula(self, node):
        kind = node[0]
        if kind in ('and', 'or'):
            children = node[1]
            # Tag / exact-author conditions join the lexeme query when words sit beside them.
            beside_words = any(_only(c, 'XD') and _contains(c, 'X') for c in children)
            inline, lexeme, rest = [], [], []
            for child in children:
                if _only(child, 'XD') and (beside_words or not _only(child, 'ID')):
                    lexeme.append(child)
                elif _only(child, 'ID'):
                    inline.append(child)
                else:
                    rest.append(child)
            parts = []
            if inline:
                group = inline[0] if len(inline) == 1 else (kind, inline)
                parts.append(self._leaf('inline', group, *_inline_sql(group)))
            if lexeme:
                group = lexeme[0] if len(lexeme) == 1 else (kind, lexeme)
                part = self._words_leaf(group)
                parts.extend(part[1] if part[0] == kind else [part])
            parts.extend(self._formula(child) for child in rest)
            return parts[0] if len(parts) == 1 else (kind, parts)
        if _only(node, 'ID'):
            return self._leaf('inline', node, *_inline_sql(node))
        atom = _atom(node)
        if atom[0] == 'X':
            return self._words_leaf(node)
        # A check on the card text.
        check = self.checks[atom[1]]
        if check['guard'] is None and (self.promote == 'all' or (self.promote and check['selective'])):
            formula = self._leaf('scan', atom, check['sql'].format(c='r.content'), check['params'])
        else:
            self.used_checks = True
            formula = ('chk', atom[1])
        return ('not', formula) if node[0] == 'not' else formula

    # ---- evaluation --------------------------------------------------------

    def _evaluate(self, formula):
        """Can the formula hold for a card that no leaf scan returns (all bits off)?"""
        kind = formula[0]
        if kind == 'bit':
            return False
        if kind == 'chk':
            return self.checks[formula[1]]['guard'] is None     # unguarded: not known yet
        if kind == 'not':
            return True
        results = [self._evaluate(child) for child in formula[1]]
        return all(results) if kind == 'and' else any(results)

    def _guard(self, index, alias):
        guard = self.checks[index]['guard']
        if guard is None:
            return None
        return f'({alias}.m & {1 << self.word_bit[guard]}) <> 0'

    def mask_sql(self, formula, mode, alias='g'):
        """(sql, params): the formula over the mask column.

        mode 'lo':   true only when the card certainly matches (checks unknown);
        mode 'hi':   true when the card may match;
        mode 'full': the real answer, reading the text for the checks (alias x.c).
        """
        kind = formula[0]
        if kind == 'bit':
            return f'({alias}.m & {1 << formula[1]}) <> 0', []
        if kind == 'chk':
            guard = self._guard(formula[1], alias)
            if mode == 'lo':
                return 'FALSE', []
            if mode == 'hi':
                return (guard or 'TRUE'), []
            check = self.checks[formula[1]]
            sql = check['sql'].format(c='x.c')
            if guard:
                sql = f'(CASE WHEN {guard} THEN {sql} ELSE FALSE END)'
            return sql, list(check['params'])
        if kind == 'not':
            inner = formula[1]
            if inner[0] == 'bit':
                return f'({alias}.m & {1 << inner[1]}) = 0', []
            guard = self._guard(inner[1], alias)
            if mode == 'lo':
                return (f'NOT ({guard})' if guard else 'FALSE'), []
            if mode == 'hi':
                return 'TRUE', []
            sql, params = self.mask_sql(inner, 'full', alias)
            return f'NOT ({sql})', params
        parts = [self.mask_sql(child, mode, alias) for child in formula[1]]
        joiner = ' AND ' if kind == 'and' else ' OR '
        return ('(' + joiner.join(sql for sql, _ in parts) + ')',
                [p for _, params in parts for p in params])


# --------------------------------------------------------------------------
# The search statement
# --------------------------------------------------------------------------

RESULT_COLUMNS = ('r.k, r.source, r.id, r.name, r.author, r.image_hash, r.added, r.tagline, '
                  'r.tags_arr[1:%s] AS tags, r.tokens, r.popularity, r.nsfw')


@dataclass
class Search:
    sql: str
    params: list
    checks: bool          # some conditions are verified against the card text
    can_promote: bool     # building again with promote=True answers some of them from the substring index


def name_projection(tree, fields=DEFAULT_FIELDS):
    """The part of a query that can match a card's name, as a tree of name terms.

    Used to rank name matches first. None when the query has no such part.
    """
    kind = tree[0]
    if kind == 'term':
        term = tree[1]
        if term.field == 'name' or (term.field is None and 'name' in fields):
            return ('term', Term('name', term.text, term.glob, term.regex))
        return None
    if kind == 'not':
        return None
    parts = [p for p in (name_projection(child, fields) for child in tree[1]) if p is not None]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else (kind, parts)


def plain_text(tree):
    """The query as typed when it is just words (to find the card named exactly that)."""
    terms = [tree] if tree[0] == 'term' else tree[1] if tree[0] == 'and' else []
    words = []
    for node in terms:
        if node[0] != 'term' or node[1].field or node[1].glob is not None or node[1].regex:
            return None
        words.append(node[1].text)
    return ' '.join(words) or None


def _order(sort, has_boost, has_exact):
    """(joins, extra columns, ORDER BY in the page subquery, ORDER BY outside)."""
    if sort == 'old':
        return '', '', 'h.k', 'p.k'
    if sort == 'name':
        return (f' JOIN {INDEX_TABLE} s ON s.k = h.k', ', lower(s.name) AS o1',
                'o1, h.k', 'p.o1, p.k')
    if sort == 'popular':
        return (f' JOIN {INDEX_TABLE} s ON s.k = h.k', ', s.popularity AS o1',
                'o1 DESC NULLS LAST, h.k DESC', 'p.o1 DESC NULLS LAST, p.k DESC')
    if sort == 'best' and (has_boost or has_exact):
        joins, columns, order = '', '', []
        if has_exact:
            joins += ' LEFT JOIN exact e ON e.k = h.k'
            columns += ', (e.k IS NULL) AS o1'
            order.append('o1')
        if has_boost:
            joins += ' LEFT JOIN boost b ON b.k = h.k'
            columns += ', (b.k IS NULL) AS o2'
            order.append('o2')
        return (joins, columns, ', '.join(order) + ', h.k DESC',
                ', '.join('p.' + o for o in order) + ', p.k DESC')
    return '', '', 'h.k DESC', 'p.k DESC'


def build_search(tree, fields=DEFAULT_FIELDS, classes=None, *, row_filter=None, sort='new',
                 boost=None, exact=None, limit=24, offset=0, tags_shown=6,
                 verify_limit=100000, promote=False, substring_index=True):
    """Build the statement that counts the matching cards and returns one page of them.

    classes maps every text of content_probes() to its (words, pure) pair.
    boost is a tree of name terms and exact a name: cards matching them are
    ranked first when sort is 'best'.

    Substring and regex content terms are normally checked card by card, after
    the other conditions have narrowed the search down. With promote=True the
    ones the substring index can find quickly get their own index scan instead
    (the better choice when the rest of the query leaves many cards).

    The statement returns one row per card of the page, each also carrying
    `total` and `undecided` (cards whose text had to be read; when that exceeds
    verify_limit nothing was read and the total is not valid). An empty page
    comes back as one row with a NULL k.
    """
    row_filter = row_filter or RowFilter()
    planner = _Planner(normalize(tree), fields, classes, promote, substring_index)
    if planner.unguarded and planner.universe:
        # Nothing else narrows the search: every card would have to be read one by
        # one, so every substring / regex term gets its own scan.
        planner = _Planner(normalize(tree), fields, classes, 'all', substring_index)
    filter_sql, filter_params = row_filter.inline()

    scans, words = [], []
    for bit, (kind, sql, params) in enumerate(planner.leaves):
        if kind == 'words':
            words.append((bit, sql, params))
        else:
            scans.append((f"SELECT r.k, {1 << bit}::bigint AS b FROM {INDEX_TABLE} r "
                          f"WHERE ({sql}){filter_sql}", params + filter_params))
    if words:
        source = row_filter.source_tsquery()
        queries, params = [], []
        for _, sql, leaf_params in words:
            if source:
                sql = f'({sql}) && {source[0]}'
                leaf_params = leaf_params + source[1]
            queries.append(sql)
            params.extend(leaf_params)
        bits = ', '.join(str(1 << bit) for bit, _, _ in words)
        scans.append((f"SELECT w.k, w.b FROM {WORDS_FUNCTION}(ARRAY[{', '.join(queries)}]::tsquery[], "
                      f"ARRAY[{bits}]::bigint[], %s, %s, %s) w", params + row_filter.function_args()))
    if planner.universe:
        scans.append((f"SELECT r.k, 0::bigint AS b FROM {INDEX_TABLE} r WHERE TRUE{filter_sql}",
                      list(filter_params)))

    ctes, params = [], []
    formula = planner.formula
    if formula == ('bit', 0) and len(scans) == 1:
        # One leaf answers the whole query: no need to combine anything.
        ctes.append(f"hits AS MATERIALIZED (SELECT u.k FROM ({scans[0][0]}) u)")
        params += scans[0][1]
    else:
        ctes.append("g AS MATERIALIZED (SELECT u.k, bit_or(u.b) AS m FROM ("
                    + ' UNION ALL '.join(sql for sql, _ in scans) + ") u GROUP BY u.k)")
        for _, scan_params in scans:
            params += scan_params
        lo, _ = planner.mask_sql(formula, 'lo')
        if planner.used_checks:
            hi, _ = planner.mask_sql(formula, 'hi')
            full, full_params = planner.mask_sql(formula, 'full', 'u')
            ctes.append(f"und AS MATERIALIZED (SELECT g.k, g.m FROM g WHERE ({hi}) AND NOT ({lo}))")
            # Read the text only for the undecided cards, once per card, and not at all
            # when there are too many of them.
            ctes.append(
                "ver AS MATERIALIZED (SELECT u.k FROM und u"
                f" JOIN {INDEX_TABLE} r ON r.k = u.k"
                " CROSS JOIN LATERAL (SELECT r.content || '' AS c OFFSET 0) x"
                f" WHERE (SELECT count(*) FROM und) <= %s AND ({full}))")
            params += [verify_limit] + full_params
            ctes.append(f"hits AS MATERIALIZED (SELECT g.k FROM g WHERE {lo}"
                        " UNION ALL SELECT ver.k FROM ver)")
        else:
            ctes.append(f"hits AS MATERIALIZED (SELECT g.k FROM g WHERE {lo})")

    has_boost = has_exact = False
    if sort == 'best':
        if exact:
            ctes.append(f"exact AS MATERIALIZED (SELECT r.k FROM {INDEX_TABLE} r WHERE r.name ILIKE %s)")
            params.append(_like_escape(exact))
            has_exact = True
        if boost is not None:
            boost_sql, boost_params = _inline_sql(boost)
            ctes.append(f"boost AS MATERIALIZED (SELECT r.k FROM {INDEX_TABLE} r WHERE {boost_sql})")
            params += boost_params
            has_boost = True
    joins, columns, inner_order, outer_order = _order(sort, has_boost, has_exact)

    undecided = '(SELECT count(*) FROM und)' if planner.used_checks else '0'
    sql = (
        "WITH " + ', '.join(ctes) +
        f" SELECT t.total, {undecided} AS undecided, {RESULT_COLUMNS}"
        " FROM (SELECT count(*) AS total FROM hits) t"
        f" LEFT JOIN (SELECT h.k{columns} FROM hits h{joins} ORDER BY {inner_order} LIMIT %s OFFSET %s) p ON TRUE"
        f" LEFT JOIN {INDEX_TABLE} r ON r.k = p.k"
        f" ORDER BY {outer_order}"
    )
    params += [tags_shown, limit, offset]
    return Search(sql, params, planner.used_checks,
                  planner.used_checks and planner.can_promote and not planner.promote)


def build_browse(row_filter=None, sort='new', limit=24, offset=0, tags_shown=6):
    """Statements for an empty query: (count sql, params), (page sql, params)."""
    row_filter = row_filter or RowFilter()
    filter_sql, filter_params = row_filter.inline()
    order = {
        'old': 'r.k',
        'name': 'lower(r.name), r.k',
        'popular': 'r.popularity DESC NULLS LAST, r.k DESC',
    }.get(sort, 'r.k DESC')
    count = (f"SELECT count(*) AS total FROM {INDEX_TABLE} r WHERE TRUE{filter_sql}", list(filter_params))
    page = (f"SELECT {RESULT_COLUMNS} FROM {INDEX_TABLE} r WHERE TRUE{filter_sql} "
            f"ORDER BY {order} LIMIT %s OFFSET %s", [tags_shown] + filter_params + [limit, offset])
    return count, page


def suggest_query(field, text, limit=12):
    """(sql, params) for autocomplete: values containing the text, most used first."""
    text = (text or '').strip()
    if field == 'tag':
        table, column, like = TAGS_TABLE, 'tag', 'LIKE lower(%s)'
    else:
        table, column, like = AUTHORS_TABLE, 'author', 'ILIKE %s'
    if not text:
        return f"SELECT {column} AS value, n FROM {table} ORDER BY n DESC, {column} LIMIT %s", [limit]
    escaped = _like_escape(text)
    return (f"SELECT {column} AS value, n FROM {table} WHERE {column} {like} "
            f"ORDER BY ({column} {like}) DESC, n DESC, {column} LIMIT %s",
            [f'%{escaped}%', f'{escaped}%', limit])
