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

Only the newest stored version of each card is indexed (the one the details
view shows); --all-versions indexes every version.

    --dry-run    rehearse the build on a sample of cards without changing
                 anything: what the index rows would look like and how long
                 loading would take
    --inspect    print a read-only description of the database (tables,
                 columns, a sample of the JSON metadata keys) and exit
"""

import argparse
import collections
import contextlib
import json
import random
import statistics
import sys
import threading
import time
from datetime import datetime, timezone

import psycopg2
import psycopg2.errors

from app import get_db_connection
from search_sql import (
    AUTHORS_TABLE, INDEX_TABLE, INDEX_VERSION, INLINE_COLUMNS, NORM_FUNCTION, SOURCES,
    TAGS_TABLE, WORDS_FUNCTION, author_key, card_facts_query, index_rows_query, norm_function_sql,
    site_rows_query, versions_query, words_function_sql,
)

BUILD_TABLE = INDEX_TABLE + '_build'
TAGS_BUILD = TAGS_TABLE + '_build'
AUTHORS_BUILD = AUTHORS_TABLE + '_build'
NORM_BUILD = NORM_FUNCTION + '_build'
SEQUENCE = 'card_search_seq'
# Cards are copied this many at a time, to show progress.
BATCH_ROWS = 1000
MIN_SERVER_VERSION = 140000
# Rows of the card tables are addressed by their position in the table (ctid).
BY_POSITION = ' WHERE r.ctid = ANY(%s::tid[])'


def log(message):
    print(message, flush=True)


def duration(seconds):
    seconds = int(seconds)
    if seconds >= 3600:
        return f'{seconds // 3600}h{seconds % 3600 // 60:02d}m'
    return f'{seconds // 60}m{seconds % 60:02d}s' if seconds >= 60 else f'{seconds}s'


def elapsed(started):
    return duration(time.monotonic() - started)


def first_line(error):
    return (str(error).strip().splitlines() or ['unknown error'])[0]


def scalar(cur, query, params=None):
    cur.execute(query, params)
    row = cur.fetchone()
    return next(iter(row.values())) if row else None


def table_exists(cur, table):
    return scalar(cur, 'SELECT to_regclass(%s) IS NOT NULL', (table,))


def tid_array(tids):
    return '{' + ','.join(f'"{tid}"' for tid in tids) + '}'


@contextlib.contextmanager
def fetching_by_position(cur):
    """While card rows are fetched by position, keep the planner from scanning their table instead.

    For a batch of a thousand positions it may estimate one pass over a small
    table as cheaper; on a big table that pass, once per batch, would never end.
    """
    cur.execute('SET enable_seqscan = off')
    try:
        yield
    finally:
        try:
            cur.execute('RESET enable_seqscan')
        except psycopg2.Error:
            pass    # the connection is gone; the error that ended the block says why


def pick_rows(cur, source, newest):
    """The rows of a card table to index (their ctids, in table order) and the table's row count."""
    cur.execute(versions_query(source, newest))
    row = cur.fetchone()
    return row['tids'] or [], row['total'] or 0


# --------------------------------------------------------------------------
# Progress of long statements
# --------------------------------------------------------------------------

# A statement of the build that runs longer than this many seconds is reported,
# and again every so often, so that a long step does not look like a hang.
REPORT_EVERY = 30

PROGRESS_QUERY = """
    SELECT a.state, left(a.query, 60) AS statement,
           EXTRACT(epoch FROM clock_timestamp() - a.query_start)::double precision AS seconds,
           v.phase AS vacuum_phase, v.heap_blks_scanned AS vacuum_done, v.heap_blks_total AS vacuum_total,
           (SELECT c.relkind = 't' FROM pg_class c WHERE c.oid = v.relid) AS vacuum_text,
           z.phase AS analyze_phase,
           i.phase AS index_phase, i.blocks_done, i.blocks_total, i.tuples_done, i.tuples_total
    FROM pg_stat_activity a
    LEFT JOIN pg_stat_progress_vacuum v ON v.pid = a.pid
    LEFT JOIN pg_stat_progress_analyze z ON z.pid = a.pid
    LEFT JOIN pg_stat_progress_create_index i ON i.pid = a.pid
    WHERE a.pid = %s
"""

# The session that holds the build lock (see build()).
LOCK_HOLDER_QUERY = """
    SELECT a.pid, left(a.query, 60) AS statement,
           EXTRACT(epoch FROM clock_timestamp() - a.backend_start)::double precision AS seconds
    FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid
    WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
      AND (l.classid::bigint << 32 | l.objid::bigint) = hashtext(%s)::bigint
"""


def progress_text(row):
    """What the server says a running statement is doing, with a percentage where it reports one."""
    def share(done, total):
        return f', {min(100 * (done or 0) // total, 100)}%' if total else ''

    if row.get('vacuum_phase'):
        part = 'the card text' if row.get('vacuum_text') else 'the table'
        done = share(row.get('vacuum_done'), row.get('vacuum_total')) if row['vacuum_phase'] == 'scanning heap' else ''
        return f"{row['vacuum_phase']} of {part}{done}"
    if row.get('analyze_phase'):
        return f"statistics, {row['analyze_phase']}"
    if row.get('index_phase'):
        if row.get('tuples_total'):
            return row['index_phase'] + share(row.get('tuples_done'), row['tuples_total'])
        return row['index_phase'] + share(row.get('blocks_done'), row.get('blocks_total'))
    return ' '.join((row.get('statement') or '').split()) or 'waiting for the server'


class Watcher(threading.Thread):
    """Reports now and then what a long statement of the build is doing.

    It runs beside the build on a connection of its own and only reads the
    server's progress views; whatever goes wrong here, the build carries on.
    """

    def __init__(self, pid, every=REPORT_EVERY):
        super().__init__(daemon=True)
        self.pid = pid
        self.every = every
        self.finished = threading.Event()

    def run(self):
        conn = None
        try:
            conn = get_db_connection()
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute("SELECT set_config('statement_timeout', '5s', false)")
            while not self.finished.wait(self.every):
                cur.execute(PROGRESS_QUERY, (self.pid,))
                row = cur.fetchone()
                if row and row['state'] == 'active' and row['seconds'] >= self.every and not self.finished.is_set():
                    log(f"    still working ({duration(row['seconds'])}): {progress_text(row)}")
        except Exception:   # pylint: disable=broad-except
            pass            # progress lines are a courtesy
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def stop(self):
        self.finished.set()
        self.join(timeout=10)


@contextlib.contextmanager
def watching(conn, every=REPORT_EVERY):
    """While the block runs, report statements on `conn` that take long."""
    watcher = Watcher(conn.get_backend_pid(), every)
    watcher.start()
    try:
        yield watcher
    finally:
        watcher.stop()


def other_build(cur):
    """A description of the build that holds the lock, for whoever was just turned away."""
    try:
        cur.execute(LOCK_HOLDER_QUERY, (INDEX_TABLE,))
        row = cur.fetchone()
    except psycopg2.Error:
        row = None
    if not row:
        return 'Another search index build is already running.'
    statement = ' '.join((row['statement'] or '').split())
    return (f"Another search index build is already running: it connected {duration(row['seconds'])} ago "
            f"and is currently running: {statement or 'nothing'}\n"
            'Let it finish. If it was interrupted (a lost connection can leave its database session behind), '
            f"end it with:  SELECT pg_terminate_backend({row['pid']});")


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def fatal(error):
    """Is this error about the server or the connection rather than about one card?"""
    code = getattr(error, 'pgcode', None)
    # No code: the client lost the server. 08 connection, 57 shutdown or cancel,
    # 53100 disk full, 53300 too many connections.
    return code is None or code[:2] in ('08', '57') or code in ('53100', '53300')


class Loader:
    """Copies the picked rows of one card table into the build table."""

    def __init__(self, cur, source, site, filler):
        self.cur = cur
        self.source = source
        self.skipped = []          # (ctid, error) of rows that could not be indexed
        self.statement = f'INSERT INTO {BUILD_TABLE} ' + index_rows_query(
            source, BY_POSITION, norm=NORM_BUILD, sequence=SEQUENCE, filler=filler, site=site)

    def load(self, tids):
        """Index the rows at these positions; returns how many were stored."""
        try:
            self.cur.execute(self.statement, (tid_array(tids),))
            return self.cur.rowcount
        except psycopg2.Error as error:
            if fatal(error):
                raise
            # One bad card must not abort the build: narrow the batch down to it.
            if len(tids) == 1:
                self.skipped.append((tids[0], first_line(error)))
                return 0
            middle = len(tids) // 2
            return self.load(tids[:middle]) + self.load(tids[middle:])

    def run(self, tids):
        started = reported = time.monotonic()
        rows = 0
        for first in range(0, len(tids), BATCH_ROWS):
            rows += self.load(tids[first:first + BATCH_ROWS])
            done = min(first + BATCH_ROWS, len(tids))
            if len(self.skipped) > 50 and len(self.skipped) * 100 > done:
                # Not a few odd cards: something is wrong with all of them.
                sys.exit(f'Stopped: {len(self.skipped):,} of the first {done:,} {self.source} cards could not be '
                         f'indexed ({self.skipped[0][1]}). The existing index was left untouched.')
            now = time.monotonic()
            if done < len(tids) and now - reported >= 10:
                reported = now
                left = (now - started) * (len(tids) - done) / done
                log(f'    {self.source}: {100 * done // len(tids)}% ({rows:,} cards, {elapsed(started)}, '
                    f'about {duration(left)} left)')
        return rows


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------

def create_index(cur, label, statement):
    started = time.monotonic()
    log(f'  indexing {label}...')
    cur.execute(statement)
    log(f'  indexed {label} in {elapsed(started)}')


def create_site_tables(cur, sources):
    """Temporary copies of what the sites' own tables say about each card.

    One small row per card (download counter, tags), so that loading the cards
    does not depend on how those tables happen to be indexed.
    """
    sites = {}
    for source in sources:
        site = SOURCES[source]['site']
        if not site:
            continue
        if not table_exists(cur, site['table']):
            log(f"  {source}: table {site['table']} does not exist; no download counts or site tags for this source")
            continue
        started = time.monotonic()
        name = f'card_search_site_{source}'
        cur.execute(f'DROP TABLE IF EXISTS pg_temp.{name}')
        cur.execute(f'CREATE TEMP TABLE {name} AS {site_rows_query(source)}')
        rows = cur.rowcount
        cur.execute(f'CREATE UNIQUE INDEX ON {name} (key)')
        cur.execute(f'ANALYZE {name}')
        sites[source] = name
        log(f"  {source}: site data of {rows:,} cards read from {site['table']} in {elapsed(started)}")
    return sites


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


def existing_sources(cur):
    sources = []
    for source, spec in SOURCES.items():
        if table_exists(cur, spec['table']):
            sources.append(source)
        else:
            log(f"Skipping {source}: table {spec['table']} does not exist")
    if not sources:
        sys.exit('None of the character tables exist in this database.')
    return sources


def build(conn, cur, args):
    if conn.server_version < MIN_SERVER_VERSION:
        sys.exit(f'PostgreSQL 14 or newer is required (this server reports {conn.server_version}).')

    cur.execute("SELECT set_config('statement_timeout', '0', false),"
                " set_config('maintenance_work_mem', %s, false),"
                " set_config('client_min_messages', 'warning', false)", (args.work_mem,))

    # One build at a time. The lock belongs to this database session and goes with it.
    cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS locked", (INDEX_TABLE,))
    if not cur.fetchone()['locked']:
        sys.exit(other_build(cur))

    with watching(conn):
        build_index(conn, cur, args)


def build_index(conn, cur, args):
    """The build itself, once this session holds the build lock."""
    sources = existing_sources(cur)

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

    sites = create_site_tables(cur, sources)

    # Which rows to index: the newest stored version of every card, unless told otherwise.
    newest = not args.all_versions
    picked = {}
    for source in sources:
        started = time.monotonic()
        picked[source], stored = pick_rows(cur, source, newest)
        versions = (f'{stored:,} stored versions of ' if stored != len(picked[source]) else '')
        log(f"  {source}: {versions}{len(picked[source]):,} cards to index ({elapsed(started)})")

    def rows_query(source):
        return index_rows_query(source, norm=NORM_BUILD, sequence=SEQUENCE, site=sites.get(source))

    # Create the empty table with the column types the source tables produce. This
    # also checks every source's query before the long part starts.
    union = ' UNION ALL '.join(rows_query(source) for source in sources)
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
    with fetching_by_position(cur):
        for source in sources:
            started = time.monotonic()
            loader = Loader(cur, source, sites.get(source), filler=not args.no_filler)
            counts[source] = loader.run(picked[source])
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

    if not newest:
        versions = scalar(cur, f'SELECT count(*) FROM (SELECT 1 FROM {BUILD_TABLE} GROUP BY source, id'
                               ' HAVING count(*) > 1) d')
        if versions:
            log(f'  note: {versions:,} cards are indexed in more than one version; every version is '
                'found by searches, the details view shows the newest')

    # Before the indexes exist: afterwards VACUUM works in parallel and needs more
    # shared memory than a default Docker container has.
    started = time.monotonic()
    log('  freezing and analysing the loaded table (it is rewritten once; on a large archive this takes a while)...')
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
    cur.execute(f'CREATE INDEX {name("card")} ON {BUILD_TABLE} (id, source)')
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
        'versions': 'newest' if newest else 'all',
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
# Looking without touching: --dry-run and --inspect
# --------------------------------------------------------------------------

SAMPLE_ROWS = 400
REHEARSAL_CARDS = 300


def read_only(cur, timeout_ms):
    """From here on the server itself refuses anything that would change the database."""
    cur.execute("SELECT set_config('default_transaction_read_only', 'on', false),"
                " set_config('statement_timeout', %s, false)", (str(timeout_ms),))


def attempt(cur, title, function):
    """Run one step; a failure is printed and does not stop the rest."""
    try:
        function()
    except psycopg2.Error as error:
        log(f'  ({title}: {first_line(error)})')


def sample_clause(rows):
    """TABLESAMPLE clause reading roughly ten times SAMPLE_ROWS rows of a table that size."""
    if not rows or rows < SAMPLE_ROWS * 20:
        return ''
    return f' TABLESAMPLE SYSTEM ({max(0.01, min(100.0, 100.0 * SAMPLE_ROWS * 10 / rows)):.4f})'


def estimated_rows(cur, table):
    return scalar(cur, 'SELECT reltuples::bigint FROM pg_class WHERE oid = %s::regclass', (table,))


def spread(values):
    """'lowest .. median .. highest' of some numbers."""
    values = sorted(values)
    if not values:
        return 'none'

    def show(value):
        return f'{value:,.0f}' if abs(value) >= 10 or float(value).is_integer() else f'{value:.3g}'
    return f'{show(values[0])} .. {show(statistics.median(values))} .. {show(values[-1])}'


def profile(value, path, into, depth=0):
    """Note what is found at every path of a JSON value."""
    entry = into.setdefault(path, {'n': 0, 'kinds': collections.Counter(), 'values': collections.Counter(),
                                   'numbers': [], 'lengths': []})
    entry['n'] += 1
    if isinstance(value, dict):
        entry['kinds']['object'] += 1
        if depth < 8:
            for key, child in value.items():
                profile(child, f'{path}.{key}' if path else str(key), into, depth + 1)
    elif isinstance(value, list):
        entry['kinds']['array'] += 1
        entry['lengths'].append(len(value))
        for child in value[:60]:
            profile(child, path + '[]', into, depth + 1)
    elif isinstance(value, bool):
        entry['kinds']['boolean'] += 1
        entry['values'][str(value).lower()] += 1
    elif isinstance(value, (int, float)):
        entry['kinds']['number'] += 1
        entry['numbers'].append(value)
    elif value is None:
        entry['kinds']['null'] += 1
    else:
        entry['kinds']['string'] += 1
        entry['values'][str(value)[:60]] += 1


def json_profile(cur, table, column, values_only=False, limit=150):
    """Print the paths found in a JSON column with the values seen there (sampled).

    `values_only` leaves out numbers and free text: only flags, short lists of
    fixed values and the elements of arrays are printed.
    """
    cur.execute(f'SELECT ({column})::jsonb AS j FROM {table}{sample_clause(estimated_rows(cur, table))}'
                f' WHERE {column} IS NOT NULL AND pg_column_size({column}) < 200000 LIMIT {SAMPLE_ROWS}')
    values = [row['j'] for row in cur.fetchall()]
    paths = {}
    for value in values:
        profile(value, '', paths)
    log(f'  {table}.{column}: {len(values)} sampled value(s)')
    printed = 0
    for path in sorted(paths):
        entry = paths[path]
        if not path:
            continue
        kinds = '/'.join(f'{kind} x{n}' for kind, n in entry['kinds'].most_common())
        detail = []
        if entry['numbers']:
            detail.append(f"numbers {spread(entry['numbers'])}")
            if max(entry['numbers']) <= 1 and min(entry['numbers']) >= 0:
                detail.append(f"{sum(1 for v in entry['numbers'] if v >= 0.5)} of them >= 0.5")
        if entry['lengths']:
            detail.append(f"{spread(entry['lengths'])} items")
        fixed = len(entry['values']) <= 12 or path.endswith('[]')
        if entry['values']:
            top = ', '.join(f'{value!r} x{n}' for value, n in entry['values'].most_common(10))
            more = len(entry['values']) - 10
            detail.append(top + (f' and {more} more' if more > 0 else '') if fixed
                          else f"{len(entry['values'])} different texts, e.g. {next(iter(entry['values']))!r}")
        if values_only and not (entry['values'] and fixed):
            continue
        printed += 1
        if printed > limit:
            log(f'      ... and more paths ({len(paths)} in all)')
            break
        log(f"      {path}  [{entry['n']}]  {kinds}" + (': ' + '; '.join(detail) if detail else ''))
    return values


def unreadable(cur, statement, tids):
    """The positions among `tids` whose cards make the statement fail, with the error."""
    try:
        cur.execute(statement, (tid_array(tids),))
        cur.fetchall()
        return []
    except psycopg2.Error as error:
        if fatal(error):
            raise
        if len(tids) == 1:
            return [(tids[0], first_line(error))]
        middle = len(tids) // 2
        return unreadable(cur, statement, tids[:middle]) + unreadable(cur, statement, tids[middle:])


def count(value):
    return 'unknown' if value is None else f'{value:,.0f}'


def rehearse(cur, source, tids, stored, picked_in):
    """Build index rows for a sample of one source's cards, store nothing, print what came out.

    Returns the estimated time (seconds) to load all of the source's cards.
    """
    spec = SOURCES[source]
    table = spec['table']
    versions = f'{stored:,} stored versions of ' if stored != len(tids) else ''
    log(f'  {source} ({table}): {versions}{len(tids):,} cards (picked in {picked_in})')
    if not tids:
        return 0

    rnd = random.Random(1)
    chunk = REHEARSAL_CARDS // 3
    if len(tids) <= REHEARSAL_CARDS:
        sample = list(tids)
    else:
        # Three stretches of neighbouring rows, as the build reads them.
        sample = []
        for _ in range(3):
            first = rnd.randrange(len(tids) - chunk)
            sample += tids[first:first + chunk]
        sample = list(dict.fromkeys(sample))

    # Timed first, while nothing of these cards is cached: the build reads them cold too.
    rows = index_rows_query(source, BY_POSITION, norm=None, sequence=None, filler=False)
    timed_query = (f'SELECT count(*) AS cards, COALESCE(avg(char_length(q.content)), 0)::bigint AS chars,'
                   f' COALESCE(max(char_length(q.content)), 0) AS longest,'
                   f' COALESCE(avg(length(q.lexemes)), 0)::bigint AS words FROM ({rows}) q')
    note = ''
    started = time.monotonic()
    try:
        cur.execute(timed_query, (tid_array(sample),))
    except psycopg2.Error as error:
        if fatal(error):
            raise
        # The build leaves such cards out and goes on; do the same here.
        bad = unreadable(cur, timed_query, sample)
        log(f'      {len(bad)} of the {len(sample)} sample cards cannot be read and would be left out, '
            f'e.g. ctid {bad[0][0]}: {bad[0][1]}')
        sample = [tid for tid in sample if tid not in {tid for tid, _ in bad}]
        if not sample:
            return 0
        note = ' (timed after a first read, so the real build may be slower)'
        started = time.monotonic()
        cur.execute(timed_query, (tid_array(sample),))
    timed = cur.fetchone()
    seconds = time.monotonic() - started
    positions = tid_array(sample)
    per_card = seconds / max(timed['cards'], 1)
    estimate = per_card * len(tids)
    log(f"      {timed['cards']} sample cards built in {seconds:.1f}s = {per_card * 1000:.1f} ms per card: "
        f"about {duration(estimate)} to load all {len(tids):,}{note}")
    log(f"      card text: {timed['chars']:,} characters on average (longest {timed['longest']:,}), "
        f"{timed['words']:,} different words on average")

    # The same cards once more, with what the site's own table adds.
    site = spec['site'] if spec['site'] and table_exists(cur, spec['site']['table']) else None
    params = [positions]
    site_rows = {}
    relation = None
    if site:
        relation = '(' + site_rows_query(
            source, f" WHERE {site['key']} IN (SELECT {spec['key']} FROM {table} r{BY_POSITION})") + ')'
        params = [positions, positions]
        cur.execute(f'SELECT e.key::text AS id, e.popularity, e.nsfw, e.name FROM {relation} e', (positions,))
        site_rows = {row['id']: row for row in cur.fetchall()}
    rows = index_rows_query(source, BY_POSITION, norm=None, sequence=None, filler=False, site=relation)
    cur.execute(f'SELECT q.id, q.name, q.author, q.tokens, q.popularity, q.tags_arr FROM ({rows}) q', params)
    cards = cur.fetchall()
    cur.execute(card_facts_query(source, BY_POSITION), (positions,))
    facts = {row['id']: row for row in cur.fetchall()}

    def fact(card, key):
        return (facts.get(card['id']) or {}).get(key)

    tokens = [card['tokens'] for card in cards if card['tokens'] is not None]
    log(f"      tokens: known for {len(tokens)} of {len(cards)} ({spread(tokens)})")
    if site:
        popularity = [card['popularity'] for card in cards if card['popularity'] is not None]
        flags = collections.Counter(str(row['nsfw']).lower() for row in site_rows.values())
        log(f"      {site['table']}: has {sum(1 for card in cards if card['id'] in site_rows)} of {len(cards)}; "
            f"downloads known for {len(popularity)} ({spread(popularity)})"
            + (f"; the site's own NSFW flag: {dict(flags)}" if site['nsfw'] else ''))
    tag_counts = [len(card['tags_arr'] or []) for card in cards]
    own = [fact(card, 'card_tags') or 0 for card in cards]
    log(f"      tags: {sum(tag_counts) / max(len(cards), 1):.1f} per card, {sum(own) / max(len(cards), 1):.1f} "
        f"of them in the card itself; {sum(1 for n in tag_counts if not n)} cards without any, "
        f"{sum(1 for n, o in zip(tag_counts, own) if n and not o)} with tags from outside the card only")
    differs = [card for card in cards if (fact(card, 'card_name') or '') != (card['name'] or '')]
    on_site = [card for card in cards if card['id'] in site_rows
               and (site_rows[card['id']]['name'] or '').strip() != (card['name'] or '')]
    log(f"      names: {len(differs)} of {len(cards)} are not the name inside the card"
        + (f", {len(on_site)} are not the name in {site['table']}" if site else ''))
    for card in (differs[:2] + on_site[:1] + [c for c in cards if c not in differs[:2] + on_site[:1]])[:4]:
        site_row = site_rows.get(card['id']) or {}
        log(f"      e.g. {card['id']!r}: name {card['name']!r}, in the card {fact(card, 'card_name')!r}"
            + (f", on the site {site_row.get('name')!r}" if site else '')
            + f"; author {card['author']!r}; tokens {count(card['tokens'])}; downloads {count(card['popularity'])}"
            + (f"; site NSFW flag {site_row.get('nsfw')}" if site and site['nsfw'] else '')
            + f"; tags {(card['tags_arr'] or [])[:10]}")
        log(f"           metadata {fact(card, 'metadata')}")
    return estimate


def dry_run(conn, cur, args):
    """Rehearse the build on a sample of cards without changing anything."""
    if conn.server_version < MIN_SERVER_VERSION:
        sys.exit(f'PostgreSQL 14 or newer is required (this server reports {conn.server_version}).')
    read_only(cur, 900000)
    log('== Dry run: nothing is stored or changed (the session is read-only)')
    sources = existing_sources(cur)
    cur.execute("SELECT pg_size_pretty(pg_database_size(current_database())) AS database,"
                " pg_size_pretty(COALESCE(pg_total_relation_size(to_regclass(%s)), 0)) AS index", (INDEX_TABLE,))
    row = cur.fetchone()
    log(f"  database {row['database']}, of which the current search index {row['index']}")

    log('== Cards and a sample of the index rows they would give')
    newest = not args.all_versions
    estimates = []
    cards = 0
    for source in sources:
        def one(source=source):
            nonlocal cards
            started = time.monotonic()
            tids, stored = pick_rows(cur, source, newest)
            cards += len(tids)
            with fetching_by_position(cur):
                estimates.append(rehearse(cur, source, tids, stored, elapsed(started)))
        attempt(cur, source, one)
    log(f'  all sources: {cards:,} cards, about {duration(sum(estimates))} to load them; '
        'creating the indexes comes on top')

    log('== What the card tables store beside the cards (metadata, sampled)')
    for source in sources:
        table = SOURCES[source]['table']
        attempt(cur, table, lambda table=table: json_profile(cur, table, 'metadata'))

    log("== Flags and fixed values in the sites' own tables (sampled)")
    for source in sources:
        site = SOURCES[source]['site']
        if site and table_exists(cur, site['table']):
            column = site['popularity'].split('->')[0].split('.')[-1]
            attempt(cur, site['table'],
                    lambda site=site, column=column: json_profile(cur, site['table'], column, values_only=True))

    log('== The "hidden" table')
    if table_exists(cur, 'hidden'):
        def hidden():
            cur.execute('SELECT "table" AS name, count(*) AS n FROM hidden GROUP BY 1 ORDER BY 2 DESC LIMIT 20')
            rows = cur.fetchall()
            log('  ' + (', '.join(f"{row['name']}: {row['n']:,}" for row in rows) or 'empty'))
            cur.execute('SELECT "table" AS name, id FROM hidden LIMIT 12')
            for row in cur.fetchall():
                log(f"      {row['name']!r} {row['id']!r}")
        attempt(cur, 'hidden', hidden)
    else:
        log('  not present')

    log('== Indexes on the card and site tables')
    tables = [SOURCES[source]['table'] for source in sources]
    tables += [SOURCES[source]['site']['table'] for source in sources if SOURCES[source]['site']]
    cur.execute("SELECT tablename, indexdef FROM pg_indexes WHERE schemaname = current_schema()"
                " AND tablename = ANY(%s) ORDER BY tablename, indexname", (tables,))
    indexes = cur.fetchall()
    for row in indexes:
        log(f"  {row['indexdef']}")
    if not indexes:
        log('  none')
    log('== End of dry run')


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
    read_only(cur, 120000)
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
        key = spec['key']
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
        here, there = columns_of(table), columns_of(site)
        for column in (c for c in ('id', 'path', 'full_path') if c in here and c in there):
            # Compared as they are when the types agree, so that the join can be hashed.
            cast = '' if here[column] == there[column] else '::text'

            def link(table=table, site=site, column=column, cast=cast):
                cur.execute(f"SELECT count(*) AS rows, count(s.key) AS linked FROM {table} d"
                            f" LEFT JOIN (SELECT DISTINCT {column}{cast} AS key FROM {site}) s"
                            f" ON s.key = d.{column}{cast}")
                row = cur.fetchone()
                log(f"  {table}.{column} -> {site}.{column}: {row['linked']:,} of {row['rows']:,} rows match")
            attempt(cur, f'{table}.{column}', link)
    log('== End of inspection')


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--dry-run', action='store_true',
                        help='rehearse the build on a sample of cards without changing anything, and exit')
    parser.add_argument('--inspect', action='store_true',
                        help='print a read-only description of the database and exit')
    parser.add_argument('--all-versions', action='store_true',
                        help='index every stored version of a card instead of only the newest; searches then '
                             'return a card once per version, while the details view always shows the newest')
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
        elif args.dry_run:
            dry_run(conn, cur, args)
        else:
            build(conn, cur, args)
    finally:
        conn.close()


if __name__ == '__main__':
    main()
