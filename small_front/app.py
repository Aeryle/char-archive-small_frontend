import json
import os
import time
from flask import Flask, render_template, request, jsonify, send_file, abort
from flask_cors import CORS
import psycopg2
import psycopg2.errors
from psycopg2.extras import RealDictCursor
from pathlib import Path

from search_query import (
    QueryError, Term, conjoin, iter_terms, normalize_fields, parse, parse_simple, to_text
)
from search_sql import (
    INDEX_TABLE, INDEX_VERSION, SORTS, SOURCES, RowFilter, build_browse, build_search,
    classify_query, content_probes, name_projection, plain_text, suggest_query
)

app = Flask(__name__)
CORS(app)

# Configuration
DB_HOST = os.environ.get('DB_HOST', 'postgres')
DB_PORT = os.environ.get('DB_PORT', '5432')
DB_NAME = os.environ.get('DB_NAME', 'char_archive')
DB_USER = os.environ.get('DB_USER', 'char_archive')
DB_PASSWORD = os.environ.get('DB_PASSWORD', 'CharArch1ve_Db_2026!')
ARCHIVE_PATH = Path(os.environ.get('ARCHIVE_PATH', '/archive'))
HASHED_DATA_PATH = ARCHIVE_PATH / 'hashed-data'
# Longest a single search query may run before it is cancelled (milliseconds).
SEARCH_TIMEOUT_MS = int(os.environ.get('SEARCH_TIMEOUT_MS', '60000'))
# Most cards whose full text one search may read to check a phrase, substring or
# regex. Above it the search is refused with advice instead of running for minutes.
SEARCH_VERIFY_LIMIT = int(os.environ.get('SEARCH_VERIFY_LIMIT', '100000'))
# Checking up to this many cards is always quick. Beyond it, a substring or regex
# term that the substring index can find is answered from that index instead.
SEARCH_QUICK_VERIFY = 2000
# Memory per sort / hash step of a search.
SEARCH_WORK_MEM = os.environ.get('SEARCH_WORK_MEM', '32MB')
BUILD_COMMAND = 'docker compose exec frontend python build_search_index.py'

def get_db_connection():
    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        cursor_factory=RealDictCursor
    )

def get_image_path(image_hash):
    """Convert image hash to file path."""
    if not image_hash or len(image_hash) < 4:
        return None
    h = image_hash.lower()
    return HASHED_DATA_PATH / h[0] / h[1] / h[2] / h[3:]

def _asset_version(name):
    """Modification time of a static file, so browsers refetch it after an update."""
    try:
        return int(os.path.getmtime(os.path.join(app.static_folder, name)))
    except OSError:
        return 0

@app.route('/')
def index():
    return render_template('index.html', asset_version=_asset_version)

def _int_arg(name, default, minimum, maximum):
    """Read an integer query parameter, falling back to the default if it is malformed."""
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))

def _optional_int(name):
    try:
        return max(0, int(request.args[name]))
    except (KeyError, TypeError, ValueError):
        return None

def _flag(name):
    return request.args.get(name, '').lower() in ('1', 'true', 'on', 'yes')

def _values(name):
    """Every non-empty value given for a repeatable parameter."""
    return [v.replace('\x00', '').strip() for v in request.args.getlist(name) if v.strip()]


class IndexUnavailable(Exception):
    """The search index is missing or was built by an older version."""

    def __init__(self, state):
        super().__init__(state)
        self.state = state

    def response(self):
        what = ('The search index has not been built yet.' if self.state == 'missing'
                else 'The search index was built by an older version and has to be rebuilt.')
        return jsonify({'error': f'{what} Run: {BUILD_COMMAND}',
                        'index': self.state, 'command': BUILD_COMMAND}), 503


def index_meta(cur):
    """Description of the search index (the JSON stored as its table comment)."""
    cur.execute("SELECT obj_description(to_regclass(%s), 'pg_class') AS meta", (INDEX_TABLE,))
    raw = cur.fetchone()['meta']
    if raw is None:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (INDEX_TABLE,))
        raise IndexUnavailable('outdated' if cur.fetchone()['present'] else 'missing')
    try:
        meta = json.loads(raw)
    except ValueError:
        meta = None
    if not isinstance(meta, dict) or meta.get('version') != INDEX_VERSION:
        raise IndexUnavailable('outdated')
    return meta


def _row_filter(meta):
    """Filters on plain columns from the request: sources, token range, safety."""
    wanted = [s for value in request.args.getlist('source') for s in value.split(',') if s.strip()]
    wanted = [s.strip() for s in wanted]
    sources = None
    if wanted and 'all' not in wanted:
        sources = [s for s in SOURCES if s in wanted]
        if set(sources) == set(meta.get('sources', SOURCES)):
            sources = None
    extras = meta.get('extras', {})
    nsfw = request.args.get('nsfw')
    return RowFilter(
        sources=sources,
        tokens_min=_optional_int('tokens_min') if extras.get('tokens') else None,
        tokens_max=_optional_int('tokens_max') if extras.get('tokens') else None,
        nsfw=nsfw if nsfw in ('hide', 'only') and extras.get('nsfw') else None,
    )


def _filter_tree():
    """The sidebar filters as a query tree. They are always literal, also in regex mode."""
    parts = []
    tags = [('term', Term('tags', tag)) for tag in _values('tag')]
    if tags:
        any_of = request.args.get('tag_mode') == 'any' and len(tags) > 1
        parts.append(('or', tags) if any_of else conjoin(tags))
    parts += [('not', ('term', Term('tags', tag))) for tag in _values('xtag')]
    authors = [('term', Term('author', author, (author,))) for author in _values('author')]
    if authors:
        parts.append(authors[0] if len(authors) == 1 else ('or', authors))
    parts.append(parse_simple(request.args.get('text', ''), field='content'))
    return conjoin(parts)


def _result(row):
    return {
        'source': row['source'], 'id': row['id'], 'name': row['name'], 'author': row['author'],
        'image_hash': row['image_hash'], 'added': row['added'], 'tagline': row['tagline'],
        'tags': row['tags'] or [], 'tokens': row['tokens'], 'popularity': row['popularity'],
        'nsfw': row['nsfw'],
    }


@app.route('/api/search')
def search():
    """Search characters. See search_query.py for the query syntax.

    Parameters:
      q          the query; mode=simple reads it as plain words, otherwise
                 (default) it is the full query language
      regex      1 = the terms of q are regular expressions (advanced mode)
      fields     comma-separated default fields for terms without a field: prefix
      source     comma-separated sources, or "all"
      tag, xtag  tags a card must / must not have (repeatable); tag_mode=any
      author     exact author (repeatable, any of them)
      text       words that must be in the card text
      sort       best (default), new, old, name, popular
      tokens_min, tokens_max, nsfw=hide|only   when the index has that data
      page, per_page
    """
    query = request.args.get('q', '').strip()
    simple = request.args.get('mode') == 'simple'
    regex = _flag('regex') and not simple
    fields = normalize_fields(request.args.get('fields'))
    sort = request.args.get('sort', 'best')
    if sort not in SORTS:
        sort = 'best'
    page = _int_arg('page', 1, 1, 1_000_000)
    per_page = _int_arg('per_page', 24, 1, 100)
    offset = (page - 1) * per_page

    try:
        query_tree = parse_simple(query) if simple else parse(query, regex=regex)
    except QueryError as e:
        return jsonify({'error': str(e), 'position': e.position, 'param': 'q'}), 400
    try:
        filter_tree = _filter_tree()
    except QueryError as e:
        return jsonify({'error': str(e), 'param': 'text'}), 400
    tree = conjoin([query_tree, filter_tree])

    started = time.monotonic()
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        meta = index_meta(cur)
        row_filter = _row_filter(meta)
        if sort == 'popular' and not meta.get('extras', {}).get('popularity'):
            sort = 'new'

        # Settings for this transaction only. Parallel plans are off because their
        # shared memory does not fit a default Docker container's /dev/shm.
        settings = {'statement_timeout': str(SEARCH_TIMEOUT_MS), 'jit': 'off',
                    'max_parallel_workers_per_gather': '0', 'work_mem': SEARCH_WORK_MEM}
        cur.execute(
            'SELECT ' + ', '.join(['set_config(%s, %s, true)'] * len(settings)),
            [value for item in settings.items() for value in item]
        )

        if tree is None:
            # Nothing to match: browse.
            (count_sql, count_params), (page_sql, page_params) = build_browse(
                row_filter, sort, per_page, offset)
            if row_filter == RowFilter():
                total = meta['cards']
            else:
                cur.execute(count_sql, count_params)
                total = cur.fetchone()['total']
            cur.execute(page_sql, page_params)
            results = [_result(row) for row in cur.fetchall()]
        else:
            patterns = [term.text for term in iter_terms(tree) if term.regex]
            if patterns:
                # Reject a malformed pattern up front rather than part-way through the scan.
                cur.execute('SELECT ' + ', '.join(["'' ~* %s"] * len(patterns)), patterns)

            # Let PostgreSQL say how each content term splits into words.
            classes = {}
            probes = content_probes(tree, fields)
            if probes:
                cur.execute(*classify_query(probes))
                classes = {probe: (row['words'], row['pure'])
                           for probe, row in zip(probes, cur.fetchall())}

            ranked = sort == 'best' and query_tree is not None
            options = dict(
                row_filter=row_filter, sort=sort, limit=per_page, offset=offset,
                substring_index=meta.get('substring_index', False),
                boost=name_projection(query_tree, fields) if ranked else None,
                exact=plain_text(query_tree) if ranked and 'name' in fields else None,
            )
            # Phrases, substrings and regexes are checked against the text of the cards
            # that the rest of the query leaves: the quickest way when few are left.
            limit = SEARCH_VERIFY_LIMIT
            plan = build_search(tree, fields, classes, verify_limit=limit, **options)
            if plan.can_promote:
                limit = min(SEARCH_QUICK_VERIFY, SEARCH_VERIFY_LIMIT)
                plan = build_search(tree, fields, classes, verify_limit=limit, **options)
            cur.execute(plan.sql, plan.params)
            rows = cur.fetchall()
            if rows[0]['undecided'] > limit and plan.can_promote:
                # Many are left: find the substring / regex terms through the substring index.
                limit = SEARCH_VERIFY_LIMIT
                plan = build_search(tree, fields, classes, verify_limit=limit, promote=True, **options)
                cur.execute(plan.sql, plan.params)
                rows = cur.fetchall()
            if rows[0]['undecided'] > limit:
                return jsonify({
                    'error': f"This search would have to read the full text of {rows[0]['undecided']:,} "
                             'cards to check a phrase or pattern. Add a tag, source or rarer word to '
                             'narrow it down.',
                    'reason': 'too_broad'}), 400
            total = rows[0]['total']
            # An empty page comes back as one row without a card.
            results = [_result(row) for row in rows if row['k'] is not None]

        cur.close()

    except IndexUnavailable as e:
        return e.response()
    except psycopg2.errors.InvalidRegularExpression as e:
        detail = (e.diag.message_primary or str(e)).strip()
        return jsonify({'error': f'Invalid regular expression: {detail.split(": ", 1)[-1]}'}), 400
    except psycopg2.errors.QueryCanceled:
        return jsonify({'error': f'Search took longer than {SEARCH_TIMEOUT_MS / 1000:g}s and was stopped. '
                                 'Try a narrower query or a single source.'}), 504
    except (psycopg2.errors.UndefinedFunction, psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
        return IndexUnavailable('outdated').response()
    except Exception as e:
        print(f"Database error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if conn is not None:
            conn.close()

    return jsonify({
        'results': results,
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': (total + per_page - 1) // per_page,
        'took_ms': round((time.monotonic() - started) * 1000),
        'sort': sort,
        # The whole search, and the sidebar filters alone, as query text.
        'query': to_text(tree, regex) if tree is not None else '',
        'filters_query': to_text(filter_tree, regex) if filter_tree is not None else '',
    })


@app.route('/api/parse')
def parse_query():
    """Check a query without running it. Returns its canonical text or the syntax error."""
    simple = request.args.get('mode') == 'simple'
    regex = _flag('regex') and not simple
    query = request.args.get('q', '')
    try:
        tree = parse_simple(query) if simple else parse(query, regex=regex)
    except QueryError as e:
        return jsonify({'ok': False, 'error': str(e), 'position': e.position})
    return jsonify({'ok': True, 'query': to_text(tree, regex) if tree is not None else ''})


@app.route('/api/suggest')
def suggest():
    """Autocomplete for tags and authors: values containing q, most used first."""
    field = request.args.get('field', 'tag')
    if field not in ('tag', 'author'):
        return jsonify({'error': 'field must be tag or author'}), 400
    text = request.args.get('q', '').replace('\x00', '')[:100]
    limit = _int_arg('limit', 12, 1, 100)
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        index_meta(cur)
        cur.execute("SELECT set_config('statement_timeout', '5000', true)")
        cur.execute(*suggest_query(field, text, limit))
        return jsonify([{'value': row['value'], 'count': row['n']} for row in cur.fetchall()])
    except IndexUnavailable as e:
        return e.response()
    except Exception as e:
        print(f"Suggest error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if conn is not None:
            conn.close()

@app.route('/api/character/<source>/<path:char_id>')
def get_character(source, char_id):
    """Get detailed character information."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        table_map = {
            'chub': ('chub_character_def', 'id', 'id = %s'),
            'generic': ('generic_character_def', 'card_data_hash', 'card_data_hash = %s'),
            'booru': ('booru_character_def', 'id', 'id = %s'),
            'webring': ('webring_character_def', 'card_data_hash', 'card_data_hash = %s'),
            'char_tavern': ('char_tavern_character_def', 'path', 'path = %s'),
            'risuai': ('risuai_character_def', 'id', 'id = %s'),
            'nyaime': ('nyaime_character_def', 'id', 'id = %s')
        }

        if source not in table_map:
            return jsonify({'error': 'Invalid source'}), 400

        table, id_col, where = table_map[source]

        cur.execute(f"""
            SELECT * FROM {table}
            WHERE {where}
            ORDER BY added DESC
            LIMIT 1
        """, (char_id,))

        result = cur.fetchone()

        # What the search index holds for this card: the tags the search matches
        # (the card's own and the site's), its token count and download counter.
        indexed = None
        if result:
            try:
                cur.execute(f"SELECT name, author, tags_arr AS tags, tokens, popularity, nsfw FROM {INDEX_TABLE}"
                            " WHERE id = %s AND source = %s ORDER BY k DESC LIMIT 1", (str(char_id), source))
                indexed = cur.fetchone()
            except psycopg2.Error:
                pass    # no usable index: the card itself is still shown
        cur.close()
        conn.close()

        if not result:
            return jsonify({'error': 'Character not found'}), 404

        # Convert to dict and handle special fields
        char_data = dict(result)
        char_data['index'] = dict(indexed, tags=indexed['tags'] or []) if indexed else None

        # Remove raw bytes from response (too large)
        if 'raw' in char_data:
            char_data['has_raw'] = True
            del char_data['raw']

        return jsonify(char_data)

    except Exception as e:
        print(f"Database error: {e}")
        return jsonify({'error': str(e)}), 500

def embed_chara_in_png(png_data, chara_json):
    """Embed character data into PNG as a tEXt chunk with keyword 'chara'."""
    import struct
    import base64
    import zlib as zlib_mod

    # Base64 encode the character JSON
    chara_b64 = base64.b64encode(chara_json.encode('utf-8'))

    # Create tEXt chunk: keyword + null separator + text
    keyword = b'chara'
    text_data = keyword + b'\x00' + chara_b64

    # Calculate CRC for the chunk (includes type + data)
    chunk_type = b'tEXt'
    crc = zlib_mod.crc32(chunk_type + text_data) & 0xffffffff

    # Build the chunk: length (4 bytes) + type (4 bytes) + data + crc (4 bytes)
    chunk = struct.pack('>I', len(text_data)) + chunk_type + text_data + struct.pack('>I', crc)

    # Find the position to insert (before IEND chunk)
    # IEND is the last 12 bytes: length(4) + 'IEND'(4) + crc(4)
    iend_pos = png_data.rfind(b'IEND')
    if iend_pos == -1:
        raise ValueError("Invalid PNG: no IEND chunk found")

    # IEND chunk starts 4 bytes before 'IEND' (the length field)
    insert_pos = iend_pos - 4

    # Insert our tEXt chunk before IEND
    new_png = png_data[:insert_pos] + chunk + png_data[insert_pos:]

    return new_png

@app.route('/api/card/<source>/<path:char_id>')
def download_card(source, char_id):
    """Download character as PNG card with embedded data."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        table_map = {
            'chub': ('chub_character_def', 'id = %s', 'name'),
            'generic': ('generic_character_def', 'card_data_hash = %s', 'name'),
            'booru': ('booru_character_def', 'id = %s', 'name'),
            'webring': ('webring_character_def', 'card_data_hash = %s', 'name'),
            'char_tavern': ('char_tavern_character_def', 'path = %s', 'path'),
            'risuai': ('risuai_character_def', 'id = %s', 'id'),
            'nyaime': ('nyaime_character_def', 'id = %s', 'id')
        }

        if source not in table_map:
            return jsonify({'error': 'Invalid source'}), 400

        table, where, name_col = table_map[source]

        cur.execute(f"""
            SELECT {name_col}, raw, image_hash, definition FROM {table}
            WHERE {where}
            ORDER BY added DESC
            LIMIT 1
        """, (char_id,))

        result = cur.fetchone()
        cur.close()
        conn.close()

        if not result:
            return jsonify({'error': 'Character not found'}), 404

        import zlib
        import io
        import json

        raw_data = result['raw']
        image_hash = result['image_hash']
        definition = result['definition']
        name = result[name_col] or char_id

        # Sanitize filename
        safe_name = "".join(c for c in str(name) if c.isalnum() or c in ' -_').strip() or 'character'

        # Decompress raw if needed
        if raw_data:
            try:
                raw_data = zlib.decompress(raw_data)
            except:
                pass

        # Check if raw_data is already a valid PNG with embedded data
        if raw_data and raw_data[:8] == b'\x89PNG\r\n\x1a\n':
            # It's already a PNG, return as-is
            return send_file(
                io.BytesIO(raw_data),
                mimetype='image/png',
                as_attachment=True,
                download_name=f"{safe_name}.png"
            )

        # Otherwise, we need to create a PNG card by embedding the definition into the image
        # Get the image file
        image_path = get_image_path(image_hash)
        if not image_path or not image_path.exists():
            return jsonify({'error': 'Image not found'}), 404

        # Read the original image
        with open(image_path, 'rb') as f:
            png_data = f.read()

        # Verify it's a PNG
        if png_data[:8] != b'\x89PNG\r\n\x1a\n':
            return jsonify({'error': 'Image is not a valid PNG'}), 500

        # Get character JSON - prefer raw (decompressed) if it's JSON, otherwise use definition
        if raw_data:
            try:
                # Check if raw_data is valid JSON
                json.loads(raw_data.decode('utf-8'))
                chara_json = raw_data.decode('utf-8')
            except:
                chara_json = json.dumps(definition, ensure_ascii=False)
        else:
            chara_json = json.dumps(definition, ensure_ascii=False)

        # Embed the character data into the PNG
        card_png = embed_chara_in_png(png_data, chara_json)

        return send_file(
            io.BytesIO(card_png),
            mimetype='image/png',
            as_attachment=True,
            download_name=f"{safe_name}.png"
        )

    except Exception as e:
        print(f"Download error: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@app.route('/api/card/<source>/<path:char_id>/json')
def download_card_json(source, char_id):
    """Download character definition as JSON."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        table_map = {
            'chub': ('chub_character_def', 'id = %s', 'name'),
            'generic': ('generic_character_def', 'card_data_hash = %s', 'name'),
            'booru': ('booru_character_def', 'id = %s', 'name'),
            'webring': ('webring_character_def', 'card_data_hash = %s', 'name'),
            'char_tavern': ('char_tavern_character_def', 'path = %s', 'path'),
            'risuai': ('risuai_character_def', 'id = %s', 'id'),
            'nyaime': ('nyaime_character_def', 'id = %s', 'id')
        }

        if source not in table_map:
            return jsonify({'error': 'Invalid source'}), 400

        table, where, name_col = table_map[source]

        cur.execute(f"""
            SELECT {name_col}, definition FROM {table}
            WHERE {where}
            ORDER BY added DESC
            LIMIT 1
        """, (char_id,))

        result = cur.fetchone()
        cur.close()
        conn.close()

        if not result:
            return jsonify({'error': 'Character not found'}), 404

        import io
        import json

        name = result[name_col] or char_id
        definition = result['definition']

        # Sanitize filename
        safe_name = "".join(c for c in str(name) if c.isalnum() or c in ' -_').strip() or 'character'

        # Convert definition to JSON string
        json_data = json.dumps(definition, indent=2, ensure_ascii=False)

        return send_file(
            io.BytesIO(json_data.encode('utf-8')),
            mimetype='application/json',
            as_attachment=True,
            download_name=f"{safe_name}.json"
        )

    except Exception as e:
        print(f"JSON download error: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/image/<image_hash>')
def serve_image(image_hash):
    """Serve character image by hash."""
    image_path = get_image_path(image_hash)

    if not image_path or not image_path.exists():
        abort(404)

    return send_file(image_path, mimetype='image/png')

@app.route('/api/stats')
def stats():
    """Card counts per source, and what the search index offers."""
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            meta = index_meta(cur)
        except IndexUnavailable as e:
            # No usable index: count the source tables directly so the page still has totals.
            counts = {}
            for name, spec in SOURCES.items():
                cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (spec['table'],))
                if cur.fetchone()['present']:
                    cur.execute(f"SELECT COUNT(*) as count FROM {spec['table']}")
                    counts[name] = cur.fetchone()['count']
            return jsonify({**counts, 'total': sum(counts.values()), 'sources': counts,
                            'index': None, 'index_state': e.state, 'command': BUILD_COMMAND})

        counts = meta.get('sources', {})
        return jsonify({
            **counts, 'total': meta['cards'], 'sources': counts,
            'index': {
                'built': meta.get('built'),
                'extras': meta.get('extras', {}),
                'substring_index': meta.get('substring_index', False),
                'versions': meta.get('versions', 'all'),
            },
        })

    except Exception as e:
        print(f"Stats error: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if conn is not None:
            conn.close()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
