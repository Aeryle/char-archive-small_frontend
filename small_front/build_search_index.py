"""Build (or rebuild) the search index that /api/search runs against.

The index is one compact table holding every card's name, author, tags and
text, plus a word index over that text. Searching needs it: without a current
index the API answers "index not built".

Run it once after the database is restored, and again whenever cards are added
or changed, or after an update that changes the index layout:

    docker compose exec frontend python build_search_index.py

Building reads every card once, so expect it to take a while. The new index is
built beside the old one and swapped in at the end; searches keep working
against the old index in the meantime. Both exist on disk until the swap.

    --inspect    print a read-only description of the database (tables,
                 columns, a sample of the JSON metadata keys) and exit
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.errors

from app import get_db_connection
from search_sql import (
    AUTHORS_TABLE, INDEX_TABLE, INDEX_VERSION, INLINE_COLUMNS, NORM_FUNCTION, SOURCES,
    TAGS_TABLE, WORDS_FUNCTION, author_key, index_rows_query, norm_function_sql, words_function_sql,
)

BUILD_TABLE = INDEX_TABLE + '_build'
TAGS_BUILD = TAGS_TABLE + '_build'
AUTHORS_BUILD = AUTHORS_TABLE + '_build'
NORM_BUILD = NORM_FUNCTION + '_build'
SEQUENCE = 'card_search_seq'
# Source rows are copied in slices of this many table pages, to show progress.
BATCH_PAGES = 250
# More line pointers than an 8 kB page can hold.
MAX_ROWS_PER_PAGE = 300
MIN_SERVER_VERSION = 140000


def log(message):
    print(message, flush=True)


def elapsed(started):
    seconds = int(time.monotonic() - started)
    return f'{seconds // 60}m{seconds % 60:02d}s' if seconds >= 60 else f'{seconds}s'


def first_line(error):
    return (str(error).strip().splitlines() or ['unknown error'])[0]


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

class Loader:
    """Copies one source table into the build table, slice by slice."""

    def __init__(self, cur, source, filler):
        self.cur = cur
        self.source = source
        self.filler = filler
        self.skipped = []          # (ctid, error) of rows that could not be indexed

    def insert(self, where, params=()):
        query = index_rows_query(self.source, where, norm=NORM_BUILD, sequence=SEQUENCE,
                                 filler=self.filler)
        self.cur.execute(f'INSERT INTO {BUILD_TABLE} {query}', params)
        return self.cur.rowcount

    def pages(self, first, last):
        """Index the cards stored in pages [first, last) (last=None: to the end)."""
        try:
            if last is None:
                return self.insert(' WHERE r.ctid >= %s::tid', (f'({first},0)',))
            return self.insert(' WHERE r.ctid >= %s::tid AND r.ctid < %s::tid',
                               (f'({first},0)', f'({last},0)'))
        except psycopg2.Error as error:
            # One bad card must not abort the build: narrow the range down to it.
            if last is None:
                self.cur.execute("SELECT pg_relation_size(%s::regclass) / current_setting('block_size')::int AS pages",
                                 (SOURCES[self.source]['table'],))
                end = max(self.cur.fetchone()['pages'], first + 1)
                return self.pages(first, end) + self.pages(end, None)
            if last - first > 1:
                middle = (first + last) // 2
                return self.pages(first, middle) + self.pages(middle, last)
            return self.rows(first, error)

    def rows(self, page, page_error):
        """Index one page row by row, skipping the rows that fail."""
        rows = 0
        failed = False
        for offset in range(1, MAX_ROWS_PER_PAGE + 1):
            ctid = f'({page},{offset})'
            try:
                rows += self.insert(' WHERE r.ctid = %s::tid', (ctid,))
            except psycopg2.Error as error:
                failed = True
                self.skipped.append((ctid, first_line(error)))
        if not failed:
            # The page failed as a whole but no single row does: report it instead of hiding it.
            self.skipped.append((f'({page},*)', first_line(page_error)))
        return rows

    def run(self):
        table = SOURCES[self.source]['table']
        self.cur.execute("SELECT pg_relation_size(%s::regclass) / current_setting('block_size')::int AS pages",
                         (table,))
        pages = self.cur.fetchone()['pages']
        started = reported = time.monotonic()
        rows = 0
        for first in range(0, max(pages, 1), BATCH_PAGES):
            last = first + BATCH_PAGES
            # No upper bound on the final slice, in case the table grew meanwhile.
            rows += self.pages(first, None if last >= pages else last)
            if last < pages and time.monotonic() - reported >= 10:
                reported = time.monotonic()
                log(f'    {self.source}: {100 * last // pages}% ({rows:,} cards, {elapsed(started)})')
        return rows


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------

def scalar(cur, query, params=None):
    cur.execute(query, params)
    row = cur.fetchone()
    return next(iter(row.values())) if row else None


def create_index(cur, label, statement):
    started = time.monotonic()
    log(f'  indexing {label}...')
    cur.execute(statement)
    log(f'  indexed {label} in {elapsed(started)}')


def swap(conn, cur):
    """Replace the live index with the finished build, in one transaction."""
    cur.execute("SELECT p.oid::regprocedure::text AS signature FROM pg_proc p"
                " WHERE p.proname = %s AND p.pronamespace = current_schema()::regnamespace", (WORDS_FUNCTION,))
    old_words = [row['signature'] for row in cur.fetchall()]
    conn.autocommit = False
    for attempt in range(1, 61):
        try:
            # Searches hold the old table only briefly; do not queue behind a slow one.
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(f'DROP TABLE IF EXISTS {INDEX_TABLE}, {TAGS_TABLE}, {AUTHORS_TABLE}')
            for signature in old_words:
                cur.execute(f'DROP FUNCTION IF EXISTS {signature}')
            cur.execute(f'DROP FUNCTION IF EXISTS {NORM_FUNCTION}(text)')
            cur.execute(f'ALTER TABLE {BUILD_TABLE} RENAME TO {INDEX_TABLE}')
            cur.execute(f'ALTER TABLE {TAGS_BUILD} RENAME TO {TAGS_TABLE}')
            cur.execute(f'ALTER TABLE {AUTHORS_BUILD} RENAME TO {AUTHORS_TABLE}')
            cur.execute(f'ALTER FUNCTION {NORM_BUILD}(text) RENAME TO {NORM_FUNCTION}')
            cur.execute(words_function_sql())
            conn.commit()
            break
        except psycopg2.errors.LockNotAvailable:
            conn.rollback()
            if attempt == 60:
                raise
            log('  waiting for running searches to finish before swapping the index in...')
            time.sleep(2)
    conn.autocommit = True


def build(conn, cur, args):
    if conn.server_version < MIN_SERVER_VERSION:
        sys.exit(f'PostgreSQL 14 or newer is required (this server reports {conn.server_version}).')

    cur.execute("SELECT set_config('statement_timeout', '0', false),"
                " set_config('maintenance_work_mem', %s, false),"
                " set_config('client_min_messages', 'warning', false)", (args.work_mem,))

    cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS locked", (INDEX_TABLE,))
    if not cur.fetchone()['locked']:
        sys.exit('Another search index build is already running.')

    sources = []
    for source, spec in SOURCES.items():
        if scalar(cur, 'SELECT to_regclass(%s) IS NOT NULL', (spec['table'],)):
            sources.append(source)
        else:
            log(f"Skipping {source}: table {spec['table']} does not exist")
    if not sources:
        sys.exit('None of the character tables exist in this database.')

    cur.execute("SELECT datcollate, datctype FROM pg_database WHERE datname = current_database()")
    locale = cur.fetchone()
    if locale['datctype'] in ('C', 'POSIX'):
        log(f"Note: this database uses the {locale['datctype']} locale. Searches will only ignore case "
            'for ASCII letters, and substring searches on non-ASCII text cannot use an index.')

    trigram = True
    try:
        cur.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
    except psycopg2.Error as error:
        trigram = False
        log(f'  pg_trgm is not available ({first_line(error)}); name, author and substring '
            'searches will scan the index table instead of using trigram indexes')

    # lz4 decompresses several times faster than the default; card text is read back
    # whenever a phrase or substring has to be checked.
    if scalar(cur, "SELECT 'lz4' = ANY(enumvals) FROM pg_settings WHERE name = 'default_toast_compression'"):
        cur.execute("SET default_toast_compression = 'lz4'")

    total_started = time.monotonic()
    stamp = time.strftime('%y%m%d%H%M%S')
    log(f'Building search index for: {", ".join(sources)}')

    # Leftovers of an interrupted build
    cur.execute(f'DROP TABLE IF EXISTS {BUILD_TABLE}, {TAGS_BUILD}, {AUTHORS_BUILD}')
    cur.execute(f'DROP FUNCTION IF EXISTS {NORM_BUILD}(text)')
    cur.execute(f'DROP SEQUENCE IF EXISTS pg_temp.{SEQUENCE}')

    cur.execute(norm_function_sql(NORM_BUILD))
    cur.execute(f'CREATE TEMP SEQUENCE {SEQUENCE}')

    # Create the empty table with the column types the source tables produce.
    union = ' UNION ALL '.join(index_rows_query(source, norm=NORM_BUILD, sequence=SEQUENCE)
                               for source in sources)
    cur.execute(f'CREATE TABLE {BUILD_TABLE} AS SELECT * FROM ({union}) rows WITH NO DATA')

    # Keep the searched columns inline and let card text, lexemes and tagline move
    # out of line, so that scanning the table reads small rows.
    cur.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
                " AND attlen = -1 AND attname = ANY(%s)", (BUILD_TABLE, list(INLINE_COLUMNS)))
    inline = [row['attname'] for row in cur.fetchall()]
    cur.execute(f'ALTER TABLE {BUILD_TABLE} '
                + ', '.join(f'ALTER COLUMN {column} SET STORAGE MAIN' for column in inline))
    cur.execute(f'ALTER TABLE {BUILD_TABLE} SET (toast_tuple_target = 256, autovacuum_enabled = off,'
                ' toast.autovacuum_enabled = off)')

    counts, skipped = {}, []
    for source in sources:
        started = time.monotonic()
        loader = Loader(cur, source, filler=not args.no_filler)
        counts[source] = loader.run()
        skipped += [(source,) + item for item in loader.skipped]
        log(f'  {source}: {counts[source]:,} cards in {elapsed(started)}')
    total = sum(counts.values())
    if skipped:
        log(f'  {len(skipped)} card(s) could not be indexed and were left out:')
        for source, ctid, error in skipped[:20]:
            log(f"    {source} {SOURCES[source]['table']} ctid {ctid}: {error}")
        if len(skipped) > 20:
            log(f'    ... and {len(skipped) - 20} more')
    if not total:
        sys.exit('No cards were found; the existing index was left untouched.')

    cur.execute(f'ALTER TABLE {BUILD_TABLE} DROP COLUMN filler')

    versions = scalar(cur, f'SELECT count(*) FROM (SELECT 1 FROM {BUILD_TABLE} GROUP BY source, id'
                           ' HAVING count(*) > 1) d')
    if versions:
        log(f'  note: {versions:,} cards are stored in more than one version; every version is '
            'searchable, the details view shows the newest')

    # Before the indexes exist: afterwards VACUUM works in parallel and needs more
    # shared memory than a default Docker container has.
    started = time.monotonic()
    cur.execute(f'VACUUM (FREEZE, ANALYZE) {BUILD_TABLE}')
    cur.execute("SELECT pg_relation_size(%s::regclass) AS heap,"
                " pg_total_relation_size(%s::regclass) AS total", (BUILD_TABLE, BUILD_TABLE))
    sizes = cur.fetchone()
    log(f"  analysed in {elapsed(started)}: {sizes['heap'] // total} bytes per card in the table itself, "
        f"{sizes['total'] // total} with text and lexemes")

    cur.execute(f'CREATE TABLE {TAGS_BUILD} AS SELECT tag, count(*)::integer AS n'
                f' FROM {BUILD_TABLE}, unnest(tags_arr) AS tag GROUP BY tag')
    cur.execute(f"CREATE TABLE {AUTHORS_BUILD} AS SELECT min(btrim(author)) AS author, count(*)::integer AS n"
                f" FROM {BUILD_TABLE} WHERE btrim(author) <> '' GROUP BY lower(btrim(author))")
    cur.execute(f'ANALYZE {TAGS_BUILD}')
    cur.execute(f'ANALYZE {AUTHORS_BUILD}')

    def name(label):
        return f'{INDEX_TABLE}_{label}_{stamp}'

    create_index(cur, 'keys', f'CREATE UNIQUE INDEX {name("k")} ON {BUILD_TABLE} (k)')
    create_index(cur, 'tags', f'CREATE INDEX {name("tags")} ON {BUILD_TABLE} USING gin (tags_arr)')
    create_index(cur, 'authors', f'CREATE INDEX {name("author")} ON {BUILD_TABLE} ({author_key("author")})')
    create_index(cur, 'sort orders',
                 f'CREATE INDEX {name("byname")} ON {BUILD_TABLE} (lower(name), k)')
    cur.execute(f'CREATE INDEX {name("bypop")} ON {BUILD_TABLE} (popularity DESC NULLS LAST, k DESC)')
    cur.execute(f'CREATE INDEX {name("tagn")} ON {TAGS_BUILD} (n DESC, tag)')
    cur.execute(f'CREATE INDEX {name("authn")} ON {AUTHORS_BUILD} (n DESC, author)')
    create_index(cur, 'words', f'CREATE INDEX {name("words")} ON {BUILD_TABLE} USING gin (lexemes)')
    substring = False
    if trigram:
        create_index(cur, 'names', f'CREATE INDEX {name("name")} ON {BUILD_TABLE} USING gin (name gin_trgm_ops)')
        cur.execute(f'CREATE INDEX {name("authsearch")} ON {BUILD_TABLE} USING gin (author_search gin_trgm_ops)')
        cur.execute(f'CREATE INDEX {name("tagtext")} ON {TAGS_BUILD} USING gin (tag gin_trgm_ops)')
        cur.execute(f'CREATE INDEX {name("authtext")} ON {AUTHORS_BUILD} USING gin (author gin_trgm_ops)')
        if not args.no_substring_index:
            create_index(cur, 'card text for substring search (the slowest step)',
                         f'CREATE INDEX {name("content")} ON {BUILD_TABLE} USING gin (content gin_trgm_ops)')
            substring = True

    cur.execute(f'SELECT count(popularity) > 0 AS popularity, count(tokens) > 0 AS tokens,'
                f' count(nsfw) > 0 AS nsfw FROM {BUILD_TABLE}')
    extras = dict(cur.fetchone())
    meta = {
        'version': INDEX_VERSION,
        'built': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'cards': total,
        'sources': counts,
        'trigram': trigram,
        'substring_index': substring,
        'extras': extras,
        'server': conn.server_version,
        'ctype': locale['datctype'],
        'skipped': len(skipped),
    }
    cur.execute(f'COMMENT ON TABLE {BUILD_TABLE} IS %s', (json.dumps(meta),))

    swap(conn, cur)

    cur.execute("SELECT pg_size_pretty(sum(pg_total_relation_size(t::regclass))) AS size"
                " FROM unnest(%s::text[]) AS t", ([INDEX_TABLE, TAGS_TABLE, AUTHORS_TABLE],))
    log(f"Done: {total:,} cards indexed in {elapsed(total_started)}, "
        f"using {cur.fetchone()['size']} of disk.")


# --------------------------------------------------------------------------
# Inspection (read-only)
# --------------------------------------------------------------------------

SAMPLE_ROWS = 400


def attempt(cur, title, function):
    """Run one inspection step; a failure is printed and does not stop the rest."""
    try:
        function()
    except psycopg2.Error as error:
        log(f'  ({title}: {first_line(error)})')


def sample_clause(rows):
    """TABLESAMPLE clause reading roughly ten times SAMPLE_ROWS rows of a table that size."""
    if not rows or rows < SAMPLE_ROWS * 20:
        return ''
    return f' TABLESAMPLE SYSTEM ({max(0.01, min(100.0, 100.0 * SAMPLE_ROWS * 10 / rows)):.4f})'


def json_inventory(cur, table, column, rows):
    """Print the keys found in a JSON column: how often, of which type, with an example."""
    sample = (f'SELECT ({column})::jsonb AS j FROM {table}{sample_clause(rows)}'
              f' WHERE {column} IS NOT NULL LIMIT {SAMPLE_ROWS}')
    cur.execute(f"SELECT jsonb_typeof(j) AS kind, count(*) AS n FROM ({sample}) s GROUP BY 1 ORDER BY 2 DESC")
    kinds = cur.fetchall()
    sampled = sum(row['n'] for row in kinds)
    log(f"  {table}.{column}: {sampled} sampled value(s): "
        + (', '.join(f"{row['n']} {row['kind']}" for row in kinds) or 'all NULL'))
    if not sampled:
        return

    summary = (
        "SELECT e.key, count(*) AS n, string_agg(DISTINCT jsonb_typeof(e.value), '/') AS types,"
        " min((e.value #>> '{}')::numeric) FILTER (WHERE jsonb_typeof(e.value) = 'number') AS low,"
        " max((e.value #>> '{}')::numeric) FILTER (WHERE jsonb_typeof(e.value) = 'number') AS high,"
        " count(*) FILTER (WHERE e.value = 'true'::jsonb) AS yes,"
        " max(jsonb_array_length(e.value)) FILTER (WHERE jsonb_typeof(e.value) = 'array') AS longest,"
        " left(max(e.value #>> '{}') FILTER (WHERE jsonb_typeof(e.value) = 'string'), 50) AS example"
    )

    def show(prefix, rows_):
        for row in rows_:
            detail = row['types']
            if row['low'] is not None:
                detail += f" {row['low']}..{row['high']}"
            if row['yes']:
                detail += f" true x{row['yes']}"
            if row['longest'] is not None:
                detail += f" up to {row['longest']} items"
            if row['example']:
                detail += f" e.g. {row['example']!r}"
            log(f"      {prefix}{row['key']}  [{row['n']}/{sampled}]  {detail}")

    # Objects: their keys, and one level below for nested objects.
    cur.execute(f"{summary} FROM ({sample}) s, jsonb_each(s.j) e WHERE jsonb_typeof(s.j) = 'object'"
                " GROUP BY e.key ORDER BY n DESC, e.key LIMIT 80")
    top = cur.fetchall()
    show('', top)
    nested = [row['key'] for row in top if 'object' in row['types']][:12]
    for key in nested:
        cur.execute(f"{summary} FROM ({sample}) s, jsonb_each(s.j -> %s) e"
                    " WHERE jsonb_typeof(s.j) = 'object' AND jsonb_typeof(s.j -> %s) = 'object'"
                    " GROUP BY e.key ORDER BY n DESC, e.key LIMIT 40", (key, key))
        show(f'{key}.', cur.fetchall())
    # Arrays of objects: the keys of their elements.
    cur.execute(f"{summary} FROM ({sample}) s, jsonb_array_elements(s.j) a, jsonb_each(a) e"
                " WHERE jsonb_typeof(s.j) = 'array' AND jsonb_typeof(a) = 'object'"
                " GROUP BY e.key ORDER BY n DESC, e.key LIMIT 40")
    show('[].', cur.fetchall())


def inspect(conn, cur):
    """Describe the database without changing anything."""
    cur.execute("SELECT set_config('statement_timeout', '120000', false)")
    log('== Server')
    cur.execute("SELECT version() AS version, current_setting('server_encoding') AS encoding,"
                " datcollate, datctype FROM pg_database WHERE datname = current_database()")
    row = cur.fetchone()
    log(f"  {row['version']}")
    log(f"  encoding {row['encoding']}, collate {row['datcollate']}, ctype {row['datctype']}")
    cur.execute("SELECT name, setting, unit FROM pg_settings WHERE name IN ('shared_buffers', 'work_mem',"
                " 'max_parallel_workers_per_gather', 'default_toast_compression', 'jit') ORDER BY name")
    log('  ' + ', '.join(f"{r['name']}={r['setting']}{r['unit'] or ''}" for r in cur.fetchall()))
    cur.execute("SELECT name, installed_version FROM pg_available_extensions WHERE name = 'pg_trgm'")
    row = cur.fetchone()
    log(f"  pg_trgm: {'not available' if not row else row['installed_version'] or 'available, not installed'}")

    log('== Tables')
    cur.execute("""
        SELECT c.oid::regclass::text AS name, c.reltuples::bigint AS rows,
               pg_size_pretty(pg_total_relation_size(c.oid)) AS size,
               (SELECT string_agg(a.attname || ' ' || format_type(a.atttypid, a.atttypmod), ', ' ORDER BY a.attnum)
                FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped) AS columns
        FROM pg_class c
        WHERE c.relkind = 'r' AND c.relnamespace = current_schema()::regnamespace
        ORDER BY c.relname""")
    tables = {row['name']: row for row in cur.fetchall()}
    for table in tables.values():
        log(f"  {table['name']}  (~{table['rows']:,} rows, {table['size']})")
        log(f"      {table['columns']}")

    def columns_of(table):
        cur.execute("SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type FROM pg_attribute a"
                    " WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped", (table,))
        return {row['name']: row['type'] for row in cur.fetchall()}

    log('== Card tables')
    for source, spec in SOURCES.items():
        table = spec['table']
        if table not in tables:
            log(f'  {table}: missing')
            continue
        key = spec['id'].split('::')[0]
        label = key.split('.')[-1]

        def card_table(table=table, key=key, label=label):
            cur.execute(f"SELECT count(*) AS rows, count(DISTINCT {key}) AS ids, count(*) - count(r.added) AS no_date,"
                        f" min(r.added) AS first, max(r.added) AS last FROM {table} r")
            row = cur.fetchone()
            log(f"  {table}: {row['rows']:,} rows, {row['ids']:,} distinct {label}, "
                f"{row['no_date']} without added, added {row['first']} .. {row['last']}")
            cur.execute(f"SELECT left({key}::text, 60) AS key, left(r.author::text, 30) AS author FROM {table} r LIMIT 3"
                        if 'author' in columns_of(table) else
                        f"SELECT left({key}::text, 60) AS key, NULL AS author FROM {table} r LIMIT 3")
            log(f'      sample {label} (author): '
                + ' | '.join(f"{r['key']!r} ({r['author']!r})" for r in cur.fetchall()))
        attempt(cur, table, card_table)

    log('== JSON columns (sampled)')
    skip = {INDEX_TABLE, TAGS_TABLE, AUTHORS_TABLE, BUILD_TABLE, TAGS_BUILD, AUTHORS_BUILD}
    for table in tables:
        if table in skip:
            continue
        for column, type_ in columns_of(table).items():
            if type_ in ('json', 'jsonb') and column != 'definition':
                attempt(cur, f'{table}.{column}',
                        lambda table=table, column=column: json_inventory(cur, table, column, tables[table]['rows']))

    log('== Hidden flags')
    for table in tables:
        if columns_of(table).get('hidden') == 'boolean':
            def hidden(table=table):
                cur.execute(f"SELECT count(*) FILTER (WHERE hidden) AS hidden, count(*) AS rows FROM {table}")
                row = cur.fetchone()
                log(f"  {table}: {row['hidden']:,} hidden of {row['rows']:,}")
            attempt(cur, table, hidden)

    log('== Links between card tables and site tables')
    for source, spec in SOURCES.items():
        table = spec['table']
        site = table[:-4] if table.endswith('_def') else None
        if table not in tables or site not in tables:
            continue
        shared = [c for c in ('id', 'path', 'full_path') if c in columns_of(table) and c in columns_of(site)]
        for column in shared:
            def link(table=table, site=site, column=column):
                cur.execute(f"SELECT count(*) AS rows, count(*) FILTER (WHERE EXISTS (SELECT 1 FROM {site} s"
                            f" WHERE s.{column}::text = d.{column}::text)) AS linked FROM {table} d")
                row = cur.fetchone()
                log(f"  {table}.{column} -> {site}.{column}: {row['linked']:,} of {row['rows']:,} rows match")
            attempt(cur, f'{table}.{column}', link)
    log('== End of inspection')


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--inspect', action='store_true',
                        help='print a read-only description of the database and exit')
    parser.add_argument('--no-substring-index', '--no-content-index', action='store_true',
                        help='skip the trigram index on card text (the largest and slowest part to build); '
                             'substring and regex searches on card text then scan it instead')
    parser.add_argument('--no-filler', action='store_true',
                        help='do not force the text of small cards out of the table rows')
    parser.add_argument('--work-mem', default='256MB',
                        help='maintenance_work_mem while building indexes (default: %(default)s)')
    args = parser.parse_args()

    conn = get_db_connection()
    conn.autocommit = True
    cur = conn.cursor()
    try:
        if args.inspect:
            inspect(conn, cur)
        else:
            build(conn, cur, args)
    finally:
        conn.close()


if __name__ == '__main__':
    main()
