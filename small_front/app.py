import os
import time
from flask import Flask, render_template, request, jsonify, send_file, abort
from flask_cors import CORS
import psycopg2
import psycopg2.errors
from psycopg2.extras import RealDictCursor
from pathlib import Path

from search_query import (
    INDEX_TABLE, INDEX_VERSION, SOURCES, QueryError,
    build_index_query, build_search_query, iter_terms, normalize_fields, parse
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

@app.route('/')
def index():
    return render_template('index.html')

def _int_arg(name, default, minimum, maximum):
    """Read an integer query parameter, falling back to the default if it is malformed."""
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))

@app.route('/api/search')
def search():
    """Search characters. See search_query.py for the query syntax.

    Parameters: q, source, page, per_page, fields (comma-separated default
    fields for terms without a field: prefix) and regex (1 = terms are regexes).
    """
    query = request.args.get('q', '').strip()
    source = request.args.get('source', 'all')
    page = _int_arg('page', 1, 1, 1_000_000)
    per_page = _int_arg('per_page', 24, 1, 100)
    fields = normalize_fields(request.args.get('fields'))
    regex = request.args.get('regex', '').lower() in ('1', 'true', 'on', 'yes')
    offset = (page - 1) * per_page

    empty = {'results': [], 'total': 0, 'page': page, 'per_page': per_page, 'pages': 0}

    try:
        tree = parse(query, regex=regex)
    except QueryError as e:
        return jsonify({'error': str(e)}), 400

    sources = list(SOURCES) if source == 'all' else [s for s in (source,) if s in SOURCES]
    if tree is None or not sources:
        return jsonify(empty)

    started = time.monotonic()
    conn = None
    indexed = False

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # Use the search index if build_search_index.py has built a current one;
        # otherwise fall back to reading the source tables directly (slow).
        cur.execute("SELECT obj_description(to_regclass(%s), 'pg_class') AS version", (INDEX_TABLE,))
        indexed = cur.fetchone()['version'] == INDEX_VERSION
        if indexed:
            matches_sql, params = build_index_query(tree, sources, fields, regex)
        else:
            matches_sql, params = build_search_query(tree, sources, fields, regex)

        # Settings for this transaction only: bound how long a search may run.
        settings = {'statement_timeout': str(SEARCH_TIMEOUT_MS)}
        if not indexed:
            # Reading cards straight from the source tables, the planner cannot see
            # how selective the predicates are and assumes every row matches. That
            # leads it to two bad choices that these settings rule out: it prices
            # handing rows back from parallel workers out of reach (so no parallel
            # scan), and it caches each card's text in a Memoize node that never hits.
            settings.update(parallel_setup_cost='0', parallel_tuple_cost='0')
            if conn.server_version >= 140000:
                settings['enable_memoize'] = 'off'
        cur.execute(
            'SELECT ' + ', '.join(['set_config(%s, %s, true)'] * len(settings)),
            [value for item in settings.items() for value in item]
        )

        if regex:
            # Reject a malformed pattern up front rather than part-way through the scan.
            patterns = [term.text for term in iter_terms(tree)]
            cur.execute('SELECT ' + ', '.join(["'' ~* %s"] * len(patterns)), patterns)

        # One scan yields both the total and the requested page. The CTE is
        # materialized so the matching runs as its own step; left inline, the
        # planner may sort every row first and only then match them one by one.
        # The LEFT JOIN keeps the total even when the page is past the last one.
        cur.execute(f"""
            WITH hits AS MATERIALIZED ({matches_sql})
            SELECT total.total_count, page.*
            FROM (SELECT COUNT(*) AS total_count FROM hits) total
            LEFT JOIN (
                SELECT * FROM hits
                ORDER BY added DESC NULLS LAST, source, id
                LIMIT %s OFFSET %s
            ) page ON TRUE
            ORDER BY page.added DESC NULLS LAST, page.source, page.id
        """, params + [per_page, offset])
        rows = [dict(r) for r in cur.fetchall()]
        total = rows[0].pop('total_count')
        results = []
        for row in rows:
            row.pop('total_count', None)
            if row['source'] is not None:   # an empty page comes back as one all-NULL row
                results.append(row)

        cur.close()

    except psycopg2.errors.InvalidRegularExpression as e:
        detail = (e.diag.message_primary or str(e)).strip()
        return jsonify({'error': f'Invalid regular expression: {detail.split(": ", 1)[-1]}'}), 400
    except psycopg2.errors.QueryCanceled:
        message = f'Search took longer than {SEARCH_TIMEOUT_MS / 1000:g}s and was stopped. '
        if indexed:
            message += 'Try a narrower query or a single source.'
        else:
            message += ('The search index has not been built, so every card had to be read. '
                        'Build it once with: python build_search_index.py (see the README).')
        return jsonify({'error': message}), 504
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
        'indexed': indexed
    })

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
        cur.close()
        conn.close()

        if not result:
            return jsonify({'error': 'Character not found'}), 404

        # Convert to dict and handle special fields
        char_data = dict(result)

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
    """Get database statistics."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        stats = {}
        tables = [
            ('chub', 'chub_character_def'),
            ('generic', 'generic_character_def'),
            ('booru', 'booru_character_def'),
            ('webring', 'webring_character_def'),
            ('char_tavern', 'char_tavern_character_def'),
            ('risuai', 'risuai_character_def'),
            ('nyaime', 'nyaime_character_def')
        ]

        total = 0
        for name, table in tables:
            cur.execute(f"SELECT COUNT(*) as count FROM {table}")
            count = cur.fetchone()['count']
            stats[name] = count
            total += count

        stats['total'] = total

        cur.close()
        conn.close()

        return jsonify(stats)

    except Exception as e:
        print(f"Stats error: {e}")
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
