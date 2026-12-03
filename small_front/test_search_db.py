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
import contextlib
import io
import json
import os
import random
import re
import unittest

from make_test_archive import Generator
from search_query import ANY, ONE, DEFAULT_FIELDS, parse
from search_sql import (
    INDEX_TABLE, INDEX_VERSION, WORD_INDEX_CHARS, _JUNK, _SEPARATORS, _UNSPACED, resolve_fields,
)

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

    def __init__(self, cards, all_versions=False):
        # Only the newest stored version of a card is indexed, unless asked otherwise.
        self.cards = [card['expect'] for card in cards
                      if card['expect'] and (all_versions or not card['superseded'])]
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

    def search(self, tree, fields=DEFAULT_FIELDS, sources=None, tokens=(None, None)):
        tree = resolve_fields(tree, fields) if tree is not None else None
        low, high = tokens

        def in_range(card):
            if low is None and high is None:
                return True
            count = card['tokens']
            return count is not None and (low is None or count >= low) and (high is None or count <= high)

        return collections.Counter(
            (card['source'], card['id']) for card in self.cards
            if (sources is None or card['source'] in sources) and in_range(card)
            and (tree is None or self.node(tree, card)))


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
        meta = cur.fetchone()['meta']
        if meta is None or json.loads(meta).get('version') != INDEX_VERSION:
            build_search_index.build(conn, cur, cls.build_options())
        cur.execute(f'SELECT count(*) AS n FROM {INDEX_TABLE}')
        cls.indexed = cur.fetchone()['n']
        conn.close()

    @staticmethod
    def build_options(**changes):
        import argparse
        options = dict(no_substring_index=False, no_filler=False, work_mem='128MB', all_versions=False)
        return argparse.Namespace(**dict(options, **changes))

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
        cur.execute(f'SELECT source, id, name, author, author_search, tags_arr, content, tokens, popularity, nsfw'
                    f' FROM {INDEX_TABLE}')
        rows = collections.defaultdict(list)
        for row in cur.fetchall():
            rows[(row['source'], row['id'])].append(row)
        conn.close()
        for card in self.reference.cards:
            candidates = rows[(card['source'], card['id'])]
            self.assertTrue(candidates, card['id'])
            row = next((r for r in candidates if r['content'] == card['content']), None)
            self.assertIsNotNone(row, f"content differs for {card['source']} {card['id']}")
            self.assertEqual(len(candidates), 1, f"{card['source']} {card['id']} is indexed once")
            self.assertEqual(row['name'], card['name'])
            self.assertEqual(row['author'], card['author'])
            self.assertEqual(row['author_search'], card['author_search'])
            self.assertEqual(row['tags_arr'] or [], card['tags'], card['name'])
            self.assertEqual(row['tokens'], card['tokens'], card['name'])
            self.assertEqual(row['popularity'], card['popularity'], card['name'])
            self.assertIsNone(row['nsfw'])

    def test_only_the_newest_version_of_a_card_is_indexed(self):
        stored = collections.Counter((card['source'], str(card['id'])) for card in self.cards if card['expect'])
        self.assertGreater(sum(1 for n in stored.values() if n > 1), 100, 'the archive has cards in several versions')
        self.assertEqual(max(self.found(q='').values()), 1)
        self.assertEqual(self.found(q='name:=Versioned'), collections.Counter({('chub', '900000001'): 1}))
        fields = ('content',)
        self.assertEqual(sum(self.check('"newer hydra"', fields).values()), 1)
        self.assertEqual(sum(self.check('"older hydra"', fields).values()), 0)
        self.assertEqual(sum(self.check('"middle hydra"', fields).values()), 0)
        # The details view shows the same version that the search matched.
        response = self.client.get('/api/character/chub/900000001')
        self.assertIn('newer hydra', response.get_json()['definition']['data']['description'])

    def test_every_stored_version_can_be_indexed_instead(self):
        import build_search_index
        every = Reference(self.cards, all_versions=True)
        conn = self.app.get_db_connection()
        conn.autocommit = True
        cur = conn.cursor()
        try:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                build_search_index.build(conn, cur, self.build_options(all_versions=True))
            self.assertIn('cards are indexed in more than one version', output.getvalue())
            self.assertIn('freezing and analysing the loaded table', output.getvalue())
            self.assertEqual(self.found(q='name:=Versioned'), collections.Counter({('chub', '900000001'): 3}))
            self.assertEqual(self.found(q='content:"older hydra"'), collections.Counter({('chub', '900000001'): 1}))
            self.assertEqual(self.found(q=''), every.search(None))
            self.assertEqual(self.found(q='content:dragon tag:fantasy'),
                             every.search(parse('content:dragon tag:fantasy')))
        finally:
            with contextlib.redirect_stdout(io.StringIO()):
                build_search_index.build(conn, cur, self.build_options())
            conn.close()
        self.assertEqual(self.found(q='name:=Versioned'), collections.Counter({('chub', '900000001'): 1}))

    def test_site_tags_are_merged_into_the_cards(self):
        by_name = {card['name']: card for card in self.reference.cards}
        self.assertEqual(by_name['Site Tags']['tags'], ['own tag', 'shared', 'site extra'])
        for query in ['tag:"site extra"', 'tag:"only on site"', 'tag:"table tag"', 'tag:sphinx', 'tag:"site only"',
                      'tag:nsfw', 'tag:"stale tag"', 'tag:versioned', 'tag:kept -tag:not']:
            with self.subTest(query=query):
                self.check(query)
        self.assertEqual(sum(self.check('tag:"only on site"').values()), 1)
        self.assertEqual(sum(self.check('tag:"stale tag"').values()), 0)
        response = self.client.get('/api/suggest', query_string={'field': 'tag', 'q': 'site'})
        self.assertIn('site only', [row['value'] for row in response.get_json()])

    def test_card_details_include_what_the_index_holds(self):
        by_name = {card['name']: card for card in self.reference.cards}
        card = by_name['Site Tags']
        data = self.client.get(f"/api/character/chub/{card['id']}").get_json()
        self.assertEqual(data['index'], {'name': 'Site Tags', 'author': 'bob', 'nsfw': None, 'popularity': 7,
                                         'tags': ['own tag', 'shared', 'site extra'], 'tokens': card['tokens']})
        self.assertEqual(data['definition']['data']['tags'], ['Own Tag', 'shared'])
        # Ids with slashes, and a card without tags or counters
        data = self.client.get('/api/character/char_tavern/pathowner/in-the-card').get_json()
        self.assertEqual(data['index']['name'], 'In The Card')
        self.assertEqual(data['index']['author'], 'pathowner')
        self.assertEqual(data['index']['tags'], [])
        self.assertIsNone(data['index']['popularity'])
        self.assertEqual(self.client.get('/api/character/chub/987654321').status_code, 404)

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

    def test_token_counts_and_downloads(self):
        extras = self.client.get('/api/stats').get_json()['index']['extras']
        self.assertEqual(extras, {'popularity': True, 'tokens': True, 'nsfw': False})
        ref = self.reference
        self.assertEqual(self.found(q='', tokens_min='100', tokens_max='500'), ref.search(None, tokens=(100, 500)))
        self.assertEqual(self.found(q='', tokens_max='0'), ref.search(None, tokens=(None, 0)))
        self.assertEqual(self.found(q='tag:fantasy', tokens_min='1000'),
                         ref.search(parse('tag:fantasy'), tokens=(1000, None)))
        self.assertEqual(self.found(q='content:dragon -content:elf', tokens_min='300', tokens_max='2500', source='chub'),
                         ref.search(parse('content:dragon -content:elf'), sources=['chub'], tokens=(300, 2500)))
        self.assertEqual(self.found(q='content:"she said"', tokens_max='900'),
                         ref.search(parse('content:"she said"'), tokens=(None, 900)))

        status, data = self.api(q='', sort='popular', per_page='100')
        self.assertEqual(data['sort'], 'popular')
        downloads = [row['popularity'] for row in data['results']]
        self.assertEqual(downloads[0], 123456)
        self.assertEqual(data['results'][0]['name'], 'Popular')
        self.assertEqual(downloads, sorted(downloads, reverse=True))
        expected = sorted((card['popularity'] for card in ref.cards if card['popularity'] is not None), reverse=True)
        self.assertEqual(downloads, expected[:100])
        # Cards without a counter come last.
        status, data = self.api(q='name:counter', sort='popular')
        self.assertEqual([row['popularity'] for row in data['results']], [4, 0, None, None])
        status, data = self.api(q='tag:fantasy', sort='popular', per_page='100')
        downloads = [row['popularity'] for row in data['results']]
        known = [value for value in downloads if value is not None]
        self.assertEqual(known, sorted(known, reverse=True))
        self.assertEqual(downloads, known + [None] * (len(downloads) - len(known)))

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

    # ---- looking without touching ------------------------------------------

    def test_dry_run_and_inspection_change_nothing(self):
        import build_search_index
        import psycopg2.errors

        def state(cur):
            cur.execute("SELECT obj_description(to_regclass(%s), 'pg_class') AS meta,"
                        " (SELECT count(*) FROM pg_class) AS relations,"
                        " (SELECT count(*) FROM pg_proc) AS functions", (INDEX_TABLE,))
            return dict(cur.fetchone())

        for name in ('dry_run', 'inspect'):
            with self.subTest(command=name):
                conn = self.app.get_db_connection()
                conn.autocommit = True
                cur = conn.cursor()
                before = state(cur)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    if name == 'dry_run':
                        build_search_index.dry_run(conn, cur, self.build_options())
                    else:
                        build_search_index.inspect(conn, cur)
                text = output.getvalue()
                # A step that failed is reported on a line of its own, in parentheses.
                self.assertEqual([line for line in text.splitlines() if line.strip().startswith('(')], [])
                self.assertEqual(state(cur), before)
                # The session itself refuses to write.
                with self.assertRaises(psycopg2.errors.ReadOnlySqlTransaction):
                    cur.execute('CREATE TABLE dry_run_wrote_something (x integer)')
                conn.close()
                if name == 'dry_run':
                    self.assertIn('2,016 stored versions of 1,681 cards', text)
                    self.assertIn('about ', text)
                    self.assertIn('with tags from outside the card only', text)
                    self.assertIn("generic_character_def.metadata", text)
                    self.assertIn("safety.bad_shit", text)
                    self.assertIn("'chub_character' '1'", text)
                    self.assertTrue(text.rstrip().endswith('== End of dry run'))
                else:
                    self.assertIn('chub_character_def.id -> chub_character.id: ', text)
                    self.assertTrue(text.rstrip().endswith('== End of inspection'))

    # ---- a build that takes long, and a second one beside it ----------------

    def test_a_long_statement_is_reported_while_it_runs(self):
        import build_search_index
        conn = self.app.get_db_connection()
        conn.autocommit = True
        cur = conn.cursor()
        try:
            cur.execute('DROP TABLE IF EXISTS card_search_progress_test')
            cur.execute('CREATE TABLE card_search_progress_test AS'
                        ' SELECT g, repeat(md5(g::text), 20) AS t FROM generate_series(1, 4000) g')
            # Slowed down, so that it is still running when the watcher looks.
            cur.execute("SELECT set_config('vacuum_cost_delay', '2ms', false),"
                        " set_config('vacuum_cost_limit', '1', false)")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                with build_search_index.watching(conn, every=0.2):
                    cur.execute('VACUUM (FREEZE) card_search_progress_test')
            self.assertRegex(output.getvalue(), r'still working \(\d+s\): scanning heap of the table, \d+%')
        finally:
            cur.execute('DROP TABLE IF EXISTS card_search_progress_test')
            conn.close()

    def test_a_second_build_is_turned_away_and_told_why(self):
        import build_search_index
        first = self.app.get_db_connection()
        first.autocommit = True
        holder = first.cursor()
        holder.execute('SELECT pg_advisory_lock(hashtext(%s)), pg_backend_pid() AS pid', (INDEX_TABLE,))
        pid = holder.fetchone()['pid']
        second = self.app.get_db_connection()
        second.autocommit = True
        try:
            with self.assertRaises(SystemExit) as stopped:
                build_search_index.build(second, second.cursor(), self.build_options())
            message = str(stopped.exception)
            self.assertIn('Another search index build is already running', message)
            self.assertIn(f'pg_terminate_backend({pid})', message)
        finally:
            first.close()
            second.close()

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
        self.assertEqual(data['total'], 1)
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


class BuildProgressTest(unittest.TestCase):
    """How the build describes a statement that takes long (no database needed)."""

    def setUp(self):
        try:
            import build_search_index
        except ImportError as error:    # the build script needs psycopg2 and Flask
            self.skipTest(str(error))
        self.text = build_search_index.progress_text

    def test_progress_of_a_long_statement(self):
        cases = [
            ({'vacuum_phase': 'scanning heap', 'vacuum_done': 50, 'vacuum_total': 200},
             'scanning heap of the table, 25%'),
            ({'vacuum_phase': 'scanning heap', 'vacuum_done': 3, 'vacuum_total': 4, 'vacuum_text': True},
             'scanning heap of the card text, 75%'),
            ({'vacuum_phase': 'truncating heap', 'vacuum_done': 4, 'vacuum_total': 4}, 'truncating heap of the table'),
            ({'analyze_phase': 'computing statistics'}, 'statistics, computing statistics'),
            ({'index_phase': 'building index', 'blocks_done': 1, 'blocks_total': 3}, 'building index, 33%'),
            ({'index_phase': 'building index: loading tuples in tree', 'blocks_done': 9, 'blocks_total': 9,
              'tuples_done': 5, 'tuples_total': 10}, 'building index: loading tuples in tree, 50%'),
            ({'index_phase': 'initializing', 'blocks_done': 0, 'blocks_total': 0}, 'initializing'),
            ({'statement': 'CREATE TABLE x\n   AS SELECT 1'}, 'CREATE TABLE x AS SELECT 1'),
            ({}, 'waiting for the server'),
        ]
        for row, expected in cases:
            with self.subTest(row=row):
                self.assertEqual(self.text(row), expected)


if __name__ == '__main__':
    unittest.main()
