"""End-to-end tests of the index build and the search, against a real PostgreSQL.

They need a throwaway database and are skipped unless SEARCH_TEST_DB=1:

    docker run -d --rm --name archive_test --shm-size=64m -p 127.0.0.1:55432:5432 \\
        -e POSTGRES_USER=char_archive -e POSTGRES_PASSWORD=test -e POSTGRES_DB=char_archive postgres:16-alpine
    SEARCH_TEST_DB=1 DB_HOST=127.0.0.1 DB_PORT=55432 DB_PASSWORD=test python -m unittest test_search_db

The database is filled by make_test_archive.py on the first run (it must be
empty) and reused afterwards. Every search result is compared with
`Reference`, an independent in-memory implementation of the documented
matching rules. SEARCH_TEST_CARDS sets the size (default 3000).
"""

import collections
import os
import random
import re
import unittest

from make_test_archive import Generator
from search_query import ANY, ONE, DEFAULT_FIELDS, parse
from search_sql import INDEX_TABLE, WORD_INDEX_CHARS, _JUNK, _SEPARATORS, _UNSPACED, resolve_fields

ENABLED = os.environ.get('SEARCH_TEST_DB') == '1'
CARDS = int(os.environ.get('SEARCH_TEST_CARDS', '3000'))
SEED = 1

_JUNK_RE = re.compile(_JUNK)
_SEPARATORS_RE = re.compile(f'[{_SEPARATORS}]+')
_UNSPACED_RE = re.compile(f'([{_UNSPACED}])')


def words_of(text):
    """The words the index sees in a text (mirrors the card_search_norm SQL function)."""
    text = _JUNK_RE.sub(' ', text.lower())
    text = _SEPARATORS_RE.sub(' ', text)
    return _UNSPACED_RE.sub(r' \1 ', text).split()


def glob_regex(parts, lower=False):
    out = []
    for part in parts:
        if part is ANY:
            out.append('.*')
        elif part is ONE:
            out.append('.')
        else:
            out.append(re.escape(part.lower() if lower else part))
    return ''.join(out)


def glob_anywhere(parts, text):
    """Does the pattern match somewhere in the text? (Linear time, unlike a '.*' regex.)"""
    position = 0
    segment = []
    for part in list(parts) + [ANY]:
        if part is not ANY:
            segment.append(part)
            continue
        if segment:
            found = re.compile(glob_regex(segment, lower=True), re.S).search(text, position)
            if not found:
                return False
            position = found.end()
            segment = []
    return True


class Reference:
    """Matches cards the slow, obvious way."""

    def __init__(self, cards):
        self.cards = [card['expect'] for card in cards if card['expect']]
        for card in self.cards:
            card['words'] = set(words_of(card['content'][:WORD_INDEX_CHARS]))

    @staticmethod
    def text_match(value, term):
        if value is None:
            return False
        if term.regex:
            return re.search(term.text, value, re.I | re.S) is not None
        if term.glob is not None:
            return re.fullmatch(glob_regex(term.glob), value, re.I | re.S) is not None
        return term.text.lower() in value.lower()

    def term(self, term, card):
        if term.field == 'name':
            return self.text_match(card['name'], term)
        if term.field == 'author':
            if term.glob is not None and not term.wildcards and not term.regex:
                return card['author'] is not None and card['author'].lower() == term.text.strip().lower()
            return self.text_match(card['author_search'], term)
        if term.field == 'tags':
            tags = card['tags']
            if term.regex:
                return any(re.search(term.text, tag, re.I) for tag in tags)
            if term.wildcards:
                if all(part is ANY for part in term.glob):
                    return bool(tags)
                pattern = glob_regex(term.glob, lower=True)
                return any(re.fullmatch(pattern, tag, re.S) for tag in tags)
            return term.text.strip().lower() in tags
        content = card['content']
        if term.regex:
            return re.search(term.text, content, re.I | re.S) is not None
        if term.wildcards:
            glob = term.glob
            if len(glob) == 2 and isinstance(glob[0], str) and glob[1] is ANY:
                words = words_of(glob[0])
                if len(words) == 1 and words[0] == glob[0].strip().lower():
                    return any(word.startswith(words[0]) for word in card['words'])
            return glob_anywhere(glob, content)
        words = words_of(term.text)
        literal = term.text.lower() in content
        if not words:
            return literal
        if len(words) == 1 and words[0] == term.text.strip().lower():
            return words[0] in card['words']
        return all(word in card['words'] for word in words) and literal

    def node(self, node, card):
        kind = node[0]
        if kind == 'term':
            return self.term(node[1], card)
        if kind == 'not':
            return not self.node(node[1], card)
        results = (self.node(child, card) for child in node[1])
        return all(results) if kind == 'and' else any(results)

    def search(self, tree, fields=DEFAULT_FIELDS, sources=None):
        tree = resolve_fields(tree, fields)
        return collections.Counter(
            (card['source'], card['id']) for card in self.cards
            if (sources is None or card['source'] in sources) and self.node(tree, card))


@unittest.skipUnless(ENABLED, 'set SEARCH_TEST_DB=1 (and DB_* for a throwaway database) to run')
class SearchDatabaseTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import app as application
        import build_search_index
        from make_test_archive import populate

        cls.app = application
        cls.client = application.app.test_client()
        cls.cards = Generator(SEED).generate(CARDS)
        cls.reference = Reference(cls.cards)

        conn = application.get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT to_regclass('chub_character_def') IS NOT NULL AS present")
        populated = cur.fetchone()['present']
        conn.rollback()
        if not populated:
            populate(conn, cls.cards, SEED)
        conn.autocommit = True
        cur.execute("SELECT obj_description(to_regclass(%s), 'pg_class') AS meta", (INDEX_TABLE,))
        if cur.fetchone()['meta'] is None:
            build_search_index.build(conn, cur, build_search_index.argparse.Namespace(
                no_substring_index=False, no_filler=False, work_mem='128MB'))
        cur.execute(f'SELECT count(*) AS n FROM {INDEX_TABLE}')
        cls.indexed = cur.fetchone()['n']
        conn.close()

    # ---- helpers -----------------------------------------------------------

    def api(self, **params):
        response = self.client.get('/api/search', query_string=params)
        return response.status_code, response.get_json()

    def found(self, **params):
        """Every result of a search, across all its pages, as a Counter of (source, id)."""
        params.setdefault('per_page', '100')
        params.setdefault('sort', 'new')
        found = collections.Counter()
        page = 1
        while True:
            status, data = self.api(page=str(page), **params)
            self.assertEqual(status, 200, data)
            found.update((row['source'], row['id']) for row in data['results'])
            if page >= data['pages']:
                break
            page += 1
        self.assertEqual(sum(found.values()), data['total'], 'total disagrees with the rows returned')
        return found

    def check(self, query, fields=None, regex=False, sources=None):
        """The API and the reference must agree on a query-language search."""
        params = {'q': query}
        if fields:
            params['fields'] = ','.join(fields)
        if regex:
            params['regex'] = '1'
        if sources:
            params['source'] = ','.join(sources)
        expected = self.reference.search(parse(query, regex), fields or DEFAULT_FIELDS, sources)
        self.assertEqual(self.found(**params), expected, f'query {query!r} fields={fields} sources={sources}')
        return expected

    # ---- the build ---------------------------------------------------------

    def test_every_readable_card_is_indexed(self):
        self.assertEqual(self.indexed, len(self.reference.cards))
        everything = collections.Counter((card['source'], card['id']) for card in self.reference.cards)
        self.assertEqual(self.found(q=''), everything)
        self.assertEqual(self.found(q='', source='chub,risuai'),
                         collections.Counter(key for key in everything.elements() if key[0] in ('chub', 'risuai')))

    def test_index_rows_match_the_cards(self):
        conn = self.app.get_db_connection()
        cur = conn.cursor()
        cur.execute(f'SELECT source, id, name, author, author_search, tags_arr, content FROM {INDEX_TABLE}')
        rows = collections.defaultdict(list)
        for row in cur.fetchall():
            rows[(row['source'], row['id'])].append(row)
        conn.close()
        for card in self.reference.cards:
            candidates = rows[(card['source'], card['id'])]
            self.assertTrue(candidates, card['id'])
            row = next((r for r in candidates if r['content'] == card['content']), None)
            self.assertIsNotNone(row, f"content differs for {card['source']} {card['id']}")
            self.assertEqual(row['name'], card['name'])
            self.assertEqual(row['author'], card['author'])
            self.assertEqual(row['author_search'], card['author_search'])
            self.assertEqual(row['tags_arr'] or [], card['tags'])

    def test_keys_are_unique_and_ordered_by_date(self):
        conn = self.app.get_db_connection()
        cur = conn.cursor()
        cur.execute(f'SELECT count(*) AS n, count(DISTINCT k) AS keys FROM {INDEX_TABLE}')
        row = cur.fetchone()
        self.assertEqual(row['n'], row['keys'])
        cur.execute(f"SELECT count(*) AS n FROM (SELECT added, lag(added) OVER (ORDER BY k) AS previous"
                    f" FROM {INDEX_TABLE} WHERE added IS NOT NULL) s"
                    " WHERE date_trunc('second', previous) > date_trunc('second', added)")
        self.assertEqual(cur.fetchone()['n'], 0)
        conn.close()

    def test_rows_are_narrow(self):
        conn = self.app.get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT pg_relation_size(%s::regclass) AS heap", (INDEX_TABLE,))
        self.assertLess(cur.fetchone()['heap'] / self.indexed, 700)
        conn.close()

    # ---- matching ----------------------------------------------------------

    def test_names_authors_tags(self):
        for query in ['elf', 'saber', 'name:elf', 'name:=elf', 'name:sab*', 'name:*er', 'name:s?ber*',
                      'author:bob', 'author:=bob', 'author:="Bob Ross"', 'author:(=bob OR =Mira)',
                      'author:b?b', 'tag:fantasy', 'tag:"dark elf"', 'tag:fan*', 'tag:*girl', 'tag:*',
                      '-tag:*', 'tag:fantasy tag:elf -tag:nsfw', 'tag:(fantasy OR elf) -name:a*',
                      'elf OR dragon', '-elf', 'tag:"  Spaced  "', 'tag:dup', 'tag:alpha tag:"gamma delta"',
                      'name:"Version One" tag:v1', 'saber -alter', '(elf OR fairy) AND (fantasy OR magic)']:
            with self.subTest(query=query):
                self.check(query)

    def test_content_words(self):
        fields = ('content',)
        for query in ['elf', 'elves', 'dragon', 'elf*', 'drag*', 'unicorn', 'gryphon', 'hippogriffs',
                      'wyvern', 'basilisk', 'manticore', 'chimera', 'kraken', 'leviathan', 'cockatrices',
                      'elf dragon', 'elf OR dragon', 'elf -dragon', '-elf', 'elf (dragon OR castle) -maid',
                      'the', 'she said', 'user', 'char', 'don', '1234', 'zzzznotaword', 'ELF', 'Dragon*']:
            with self.subTest(query=query):
                self.check(query, fields)

    def test_content_phrases_and_punctuation(self):
        fields = ('content',)
        for query in ['"she said"', '"long ears"', '"half-elf"', 'half-elf', '"don\'t"', "don't", '"{{user}}"',
                      '"c++"', '"e-mail@x.com"', '"end.she"', '"fancy quotes"', '"“fancy"', '"stars♥"',
                      '"cats😀dogs"', '"said."', '"!"', '"second line"', '"\\"quoted\\" basilisk"',
                      '-"she said"', '"she said" OR unicorn', 'tag:fantasy "she said"',
                      'name:saber "the"', '"hydra version"', '"older hydra"']:
            with self.subTest(query=query):
                self.check(query, fields)

    def test_content_scripts_without_spaces(self):
        fields = ('content',)
        for query in ['魔法', '魔', '魔法使い', '微笑', '少女は森', '마법사', '학교', '魔法学院学习', '法魔', '고양이를',
                      '魔法 elf', '-魔法 tag:elf']:
            with self.subTest(query=query):
                self.check(query, fields)

    def test_content_substrings_and_regex(self):
        fields = ('content',)
        for query in ['*lf*', 'e?f', '*ragon', 'dra*on', 'tag:fantasy *lf*', '-*zz*', 'unicorn OR *ryphon*']:
            with self.subTest(query=query):
                self.check(query, fields)
        for query in ['dragon.{0,10}castle', '^hello', 'gr[yi]phon', 'content:hydra name:^Vers',
                      'tag:^fan', 'tag:"^dark elf$"', 'name:"^(saber|rin)"', '-content:elf']:
            with self.subTest(query=query):
                self.check(query, fields, regex=True)

    def test_default_fields_and_sources(self):
        for fields in [('name',), ('tags',), ('name', 'author', 'tags', 'content'), ('author', 'content')]:
            for query in ['elf', 'elf dragon', 'bob', 'saber -alter', '"she said" OR fantasy']:
                with self.subTest(query=query, fields=fields):
                    self.check(query, fields)
        for sources in [['chub'], ['risuai', 'generic'], ['booru', 'webring', 'nyaime', 'char_tavern']]:
            for query in ['elf', 'content:dragon', '-content:elf', 'tag:fantasy content:"she said"', '-tag:*']:
                with self.subTest(query=query, sources=sources):
                    self.check(query, sources=sources)

    def test_random_queries(self):
        rnd = random.Random(11)
        cards = self.reference.cards
        names = [c['name'] for c in cards if c['name']]
        tags = sorted({tag for c in cards for tag in c['tags']})
        authors = sorted({c['author_search'] for c in cards if c['author_search']})
        words = ['elf', 'dragon', 'castle', 'maid', 'the', 'she', 'magic', 'sword', 'user', 'saber', 'fantasy']

        def phrase():
            content = rnd.choice(cards)['content']
            found = re.findall(r'[a-z]+(?: [a-z]+){1,2}', content[:2000])
            return rnd.choice(found) if found else 'she said'

        def term():
            kind = rnd.randrange(12)
            if kind == 0:
                return 'name:' + rnd.choice(names).split()[0].lower()
            if kind == 1:
                return f'tag:"{rnd.choice(tags)}"'
            if kind == 2:
                return f'author:"{rnd.choice(authors)}"'
            if kind == 3:
                return f'content:"{phrase()}"'
            if kind == 4:
                return 'content:' + rnd.choice(words) + rnd.choice(['', '*'])
            if kind == 5:
                return f'tag:{rnd.choice(tags).split()[0][:3]}*'
            if kind == 6:
                return f'author:="{rnd.choice(authors)}"'
            if kind == 7:
                return f'content:*{rnd.choice(words)[1:]}*'
            return rnd.choice(words)

        def tree(depth):
            roll = rnd.random()
            if depth == 0 or roll < 0.45:
                return term()
            if roll < 0.6:
                return '-' + tree(0) if rnd.random() < 0.6 else f'-({tree(depth - 1)})'
            joiner = ' OR ' if rnd.random() < 0.45 else ' '
            return '(' + joiner.join(tree(depth - 1) for _ in range(rnd.randint(2, 3))) + ')'

        for _ in range(int(os.environ.get('SEARCH_TEST_RANDOM', '150'))):
            query = tree(3)
            fields = rnd.choice([DEFAULT_FIELDS, ('name', 'author', 'tags', 'content'), ('content',), ('name', 'content')])
            sources = rnd.choice([None, None, ['chub'], ['risuai', 'generic', 'webring']])
            with self.subTest(query=query, fields=fields, sources=sources):
                self.check(query, fields, sources=sources)

    # ---- the API -----------------------------------------------------------

    def test_simple_mode_and_filters(self):
        ref = self.reference
        self.assertEqual(self.found(q='elf (and) -dragon "she said', mode='simple', fields='content'),
                         ref.search(parse('elf "(and)" -dragon "she said"'), ('content',)))
        self.assertEqual(self.found(q='', tag=['fantasy', 'elf'], xtag='nsfw', text='dragon -maid'),
                         ref.search(parse('tag:fantasy tag:elf -tag:nsfw content:dragon -content:maid')))
        self.assertEqual(self.found(q='', tag=['fantasy', 'elf'], tag_mode='any', author=['bob', 'Mira']),
                         ref.search(parse('tag:(fantasy OR elf) author:(=bob OR =Mira)')))
        # Filters stay literal when the query itself is a regex.
        self.assertEqual(self.found(q='name:^s', regex='1', tag='dark elf', text='dragon'),
                         ref.search(('and', [parse('name:^s', True), parse('tag:"dark elf" content:dragon')])))
        status, data = self.api(q='elf', tag='fantasy', author='bob')
        self.assertEqual(data['query'], 'elf tag:fantasy author:=bob')
        self.assertEqual(data['filters_query'], 'tag:fantasy author:=bob')

    def test_sorting_and_ranking(self):
        status, data = self.api(q='', sort='new', per_page='100')
        dates = [row['added'] for row in data['results'] if row['added']]
        self.assertTrue(dates)
        status, data = self.api(q='saber', mode='simple', sort='best', per_page='50')
        names = [row['name'].lower() for row in data['results']]
        exact = [name == 'saber' for name in names]
        self.assertTrue(exact[0], names[:5])
        self.assertEqual(exact, sorted(exact, reverse=True), 'cards named exactly "saber" come first')
        contains = ['saber' in name for name in names]
        self.assertEqual(contains, sorted(contains, reverse=True), 'then the names that contain it')
        status, data = self.api(q='tag:fantasy', sort='name', per_page='100')
        names = [row['name'].lower() for row in data['results']]
        self.assertEqual(len(names), 100)
        status, data = self.api(q='content:dragon', sort='old', per_page='5')
        status, newest = self.api(q='content:dragon', sort='new', per_page='5')
        self.assertNotEqual([r['id'] for r in data['results']], [r['id'] for r in newest['results']])

    def test_errors(self):
        status, data = self.api(q='(elf OR')
        self.assertEqual(status, 400)
        self.assertEqual(data['position'], 7)
        status, data = self.api(q='name:"(" tag:x', regex='1')
        self.assertEqual(status, 400)
        self.assertIn('Invalid regular expression', data['error'])
        status, data = self.api(q='(elf OR', mode='simple')
        self.assertEqual(status, 200)

    def test_suggestions(self):
        response = self.client.get('/api/suggest', query_string={'field': 'tag', 'q': 'fan'})
        values = [row['value'] for row in response.get_json()]
        self.assertEqual(values[0], 'fantasy')
        response = self.client.get('/api/suggest', query_string={'field': 'author', 'q': 'bob'})
        self.assertIn('bob', [row['value'] for row in response.get_json()])
        response = self.client.get('/api/suggest', query_string={'field': 'tag'})
        counts = [row['count'] for row in response.get_json()]
        self.assertEqual(counts, sorted(counts, reverse=True))

    # ---- what a search reads -----------------------------------------------

    def toast_blocks(self, **params):
        """Blocks of out-of-line card text / lexemes read by one search."""
        counts = []
        original = self.app.get_db_connection

        class Counting:
            """A connection that notes what its transaction read before it closes."""

            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def close(self):
                cur = self.conn.cursor()
                cur.execute("SELECT pg_stat_get_xact_blocks_fetched(reltoastrelid) AS blocks"
                            " FROM pg_class WHERE oid = %s::regclass", (INDEX_TABLE,))
                counts.append(cur.fetchone()['blocks'])
                self.conn.close()

        def connect():
            return Counting(original())

        self.app.get_db_connection = connect
        try:
            status, data = self.api(**params)
        finally:
            self.app.get_db_connection = original
        self.assertEqual(status, 200, data)
        return counts[-1], data

    def test_word_searches_never_read_card_text(self):
        for params in [dict(q='content:the'), dict(q='content:(elf OR dragon) -content:maid'),
                       dict(q='the', fields='name,author,tags,content', mode='simple'),
                       dict(q='', text='elf dragon', tag='fantasy', xtag='nsfw', source='chub'),
                       dict(q='content:elf*'), dict(q='-content:the'), dict(q='content:魔')]:
            with self.subTest(params=params):
                blocks, data = self.toast_blocks(per_page='1', **params)
                # Only the one card shown may have its (out-of-line) tagline fetched.
                self.assertLessEqual(blocks, 4, params)

    def test_phrases_read_only_the_cards_the_rest_allows(self):
        common, _ = self.toast_blocks(q='content:"she said"', per_page='1')
        narrowed, data = self.toast_blocks(q='name:"Versioned" content:"she said" OR name:"Versioned" content:"hydra version"',
                                           per_page='1')
        self.assertEqual(data['total'], 2)
        self.assertLess(narrowed, 40)
        self.assertGreater(common, narrowed * 5)

    def test_too_broad_checks_are_refused(self):
        original = self.app.SEARCH_VERIFY_LIMIT
        self.app.SEARCH_VERIFY_LIMIT = 50
        try:
            status, data = self.api(q='content:"she said"')
            self.assertEqual(status, 400)
            self.assertEqual(data['reason'], 'too_broad')
            # A substring term is answered from the substring index instead.
            status, data = self.api(q='content:the content:*ryphon*')
            self.assertEqual(status, 200)
            self.assertEqual(data['total'], sum(self.reference.search(parse('content:the content:*ryphon*')).values()))
        finally:
            self.app.SEARCH_VERIFY_LIMIT = original

    def test_substring_index_is_used_when_many_cards_are_left(self):
        expected = sum(self.reference.search(parse('content:*ryphon* tag:fantasy')).values())
        checked, data = self.toast_blocks(q='content:*ryphon* tag:fantasy', per_page='1')
        self.assertEqual(data['total'], expected)
        original = self.app.SEARCH_QUICK_VERIFY
        self.app.SEARCH_QUICK_VERIFY = 10       # "many" = more than 10 cards with the tag
        try:
            indexed, data = self.toast_blocks(q='content:*ryphon* tag:fantasy', per_page='1')
        finally:
            self.app.SEARCH_QUICK_VERIFY = original
        self.assertEqual(data['total'], expected)
        self.assertLess(indexed, 30)
        self.assertGreater(checked, indexed * 3)


if __name__ == '__main__':
    unittest.main()
