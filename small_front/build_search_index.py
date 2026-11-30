"""Build (or rebuild) the search index that /api/search runs against.

The index is one compact table holding every card's name, author, tags and
text. Without it a tag or content search has to read the large `definition`
column of every card, which takes minutes on a full archive.

Run it once after the database is restored, and again whenever cards are added
or changed:

    docker compose exec frontend python build_search_index.py

Building reads every card once, so expect it to take a while. The new index is
built beside the old one and swapped in at the end; searches keep working
(against the old index, or the slow way if there is none) in the meantime.
"""

import argparse
import sys
import time

import psycopg2

from app import get_db_connection
from search_query import (
    INDEX_TABLE, INDEX_TRIGRAM_COLUMNS, INDEX_VERSION, SOURCES, index_rows_query
)

BUILD_TABLE = INDEX_TABLE + '_build'
# Source rows are copied in slices of this many table pages, to show progress.
BATCH_PAGES = 250


def log(message):
    print(message, flush=True)


def elapsed(started):
    seconds = int(time.monotonic() - started)
    return f'{seconds // 60}m{seconds % 60:02d}s' if seconds >= 60 else f'{seconds}s'


def copy_source(cur, source, sliced):
    """Insert one source's rows into the build table. Returns the row count."""
    table = SOURCES[source]['table']
    insert = f'INSERT INTO {BUILD_TABLE} {index_rows_query(source)}'
    started = time.monotonic()

    if not sliced:
        cur.execute(insert)
        return cur.rowcount

    cur.execute("SELECT pg_relation_size(%s::regclass) / current_setting('block_size')::int AS pages",
                (table,))
    pages = cur.fetchone()['pages']
    rows, reported = 0, time.monotonic()
    for first in range(0, max(pages, 1), BATCH_PAGES):
        last = first + BATCH_PAGES
        if last >= pages:
            # No upper bound on the final slice, in case the table grew meanwhile.
            cur.execute(f'{insert} WHERE r.ctid >= %s::tid', (f'({first},0)',))
        else:
            cur.execute(f'{insert} WHERE r.ctid >= %s::tid AND r.ctid < %s::tid',
                        (f'({first},0)', f'({last},0)'))
        rows += cur.rowcount
        if last < pages and time.monotonic() - reported >= 10:
            reported = time.monotonic()
            log(f'    {source}: {100 * last // pages}% ({rows:,} cards, {elapsed(started)})')
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--no-content-index', action='store_true',
                        help='skip the trigram index on card text (the largest and slowest part '
                             'to build); content searches then scan the index table instead')
    parser.add_argument('--work-mem', default='256MB',
                        help='maintenance_work_mem while building indexes (default: %(default)s)')
    args = parser.parse_args()

    conn = get_db_connection()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT set_config('statement_timeout', '0', false),"
                " set_config('maintenance_work_mem', %s, false)", (args.work_mem,))

    cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS locked", (INDEX_TABLE,))
    if not cur.fetchone()['locked']:
        sys.exit('Another search index build is already running.')

    sources = []
    for source, spec in SOURCES.items():
        cur.execute('SELECT to_regclass(%s) IS NOT NULL AS present', (spec['table'],))
        if cur.fetchone()['present']:
            sources.append(source)
        else:
            log(f"Skipping {source}: table {spec['table']} does not exist")
    if not sources:
        sys.exit('None of the character tables exist in this database.')

    total_started = time.monotonic()
    log(f'Building search index for: {", ".join(sources)}')

    # Create the empty table with the column types the source tables produce.
    cur.execute(f'DROP TABLE IF EXISTS {BUILD_TABLE}')
    union = ' UNION ALL '.join(index_rows_query(source) for source in sources)
    cur.execute(f'CREATE TABLE {BUILD_TABLE} AS SELECT * FROM ({union}) rows WITH NO DATA')

    # Slicing by page range needs TID range scans (PostgreSQL 14+).
    sliced = conn.server_version >= 140000
    total = 0
    for source in sources:
        started = time.monotonic()
        rows = copy_source(cur, source, sliced)
        total += rows
        log(f'  {source}: {rows:,} cards in {elapsed(started)}')

    trigram = True
    try:
        cur.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
    except psycopg2.Error as e:
        trigram = False
        log(f'  pg_trgm is not available ({str(e).strip().splitlines()[0]}); '
            'searches will scan the index table instead of using trigram indexes')

    index_names = []
    if trigram:
        for column in INDEX_TRIGRAM_COLUMNS:
            if column == 'content' and args.no_content_index:
                continue
            started = time.monotonic()
            log(f'  indexing {column}...')
            cur.execute(f'CREATE INDEX {BUILD_TABLE}_{column}_trgm ON {BUILD_TABLE} '
                        f'USING gin ({column} gin_trgm_ops)')
            index_names.append(f'{column}_trgm')
            log(f'  indexed {column} in {elapsed(started)}')

    cur.execute(f'ANALYZE {BUILD_TABLE}')
    cur.execute(f"COMMENT ON TABLE {BUILD_TABLE} IS '{INDEX_VERSION}'")

    # Swap the finished index in.
    conn.autocommit = False
    cur.execute(f'DROP TABLE IF EXISTS {INDEX_TABLE}')
    cur.execute(f'ALTER TABLE {BUILD_TABLE} RENAME TO {INDEX_TABLE}')
    for name in index_names:
        cur.execute(f'ALTER INDEX {BUILD_TABLE}_{name} RENAME TO {INDEX_TABLE}_{name}')
    conn.commit()

    cur.execute('SELECT pg_size_pretty(pg_total_relation_size(%s::regclass)) AS size', (INDEX_TABLE,))
    log(f"Done: {total:,} cards indexed in {elapsed(total_started)}, "
        f"using {cur.fetchone()['size']} of disk.")
    conn.close()


if __name__ == '__main__':
    main()
