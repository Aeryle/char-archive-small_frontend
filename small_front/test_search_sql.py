"""Tests for the SQL generator (no database needed; test_search_db.py runs the SQL).

Run from this directory with:  python -m unittest
"""

import random
import re
import unittest

from search_query import QueryError, Term, normalize, parse, parse_simple
from search_sql import (
    INDEX_TABLE, SOURCES, WORDS_FUNCTION, RowFilter, _Planner, build_browse, build_search,
    card_facts_query, classify_query, content_probes, index_rows_query, name_projection,
    norm_function_sql, plain_text, site_rows_query, suggest_query, versions_query, words_function_sql,
)

ALL_FIELDS = ('name', 'author', 'tags', 'content')


def classify(tree, fields=ALL_FIELDS):
    """Stand-in for the database's answer to classify_query()."""
    classes = {}
    for probe in content_probes(tree, fields):
        words = re.findall(r'[a-z0-9]+', probe.lower())
        classes[probe] = (len(words), ' '.join(words) == probe.lower().strip())
    return classes


def plan(query, fields=ALL_FIELDS, promote=False, regex=False, substring_index=True):
    tree = normalize(parse(query, regex))
    return _Planner(tree, fields, classify(tree, fields), promote, substring_index)


def search(query, fields=ALL_FIELDS, regex=False, **options):
    tree = parse(query, regex)
    return build_search(tree, fields, classify(tree, fields), **options)


class IndexLayoutTest(unittest.TestCase):
    def test_rows_query_covers_every_source(self):
        columns = None
        for source, spec in SOURCES.items():
            for site in (None, 'site_rows'):
                with self.subTest(source=source, site=site):
                    sql = index_rows_query(source, ' WHERE r.ctid = ANY(%s::tid[])', site=site)
                    self.assertIn(f"FROM {spec['table']} r", sql)
                    self.assertEqual(sql.count('%'), 1, 'only the placeholder of the WHERE clause')
                    outer = sql[:sql.index('FROM (SELECT')]
                    names = re.findall(r' AS (\w+)(?:,| $)', outer) + re.findall(r'b\.(\w+)(?=,)', outer)
                    columns = columns or sorted(set(names))
                    self.assertEqual(sorted(set(names)), columns)
                    for column in ('k', 'tags_arr', 'content', 'lexemes', 'popularity', 'tokens', 'nsfw', 'filler'):
                        self.assertIn(column, names)
                    self.assertEqual('LEFT JOIN site_rows e ON e.key = ' + spec['key'] in sql, bool(site))
                    self.assertEqual('e.popularity AS popularity' in sql, bool(site))
                    self.assertIn("->'totalTokens'", sql)

    def test_rows_query_for_a_read_only_rehearsal(self):
        # No database function, no sequence, and still no stray % for the driver to trip over.
        for source in SOURCES:
            with self.subTest(source=source):
                sql = index_rows_query(source, ' WHERE r.ctid = ANY(%s::tid[])', norm=None, sequence=None,
                                       filler=False)
                self.assertEqual(sql.count('%'), 1)
                self.assertNotIn('nextval', sql)
                self.assertNotIn('card_search_norm', sql)
                self.assertEqual(sql.count('regexp_replace'), 3)

    def test_site_tables(self):
        with_site = sorted(source for source, spec in SOURCES.items() if spec['site'])
        self.assertEqual(with_site, ['char_tavern', 'chub', 'nyaime', 'risuai'])
        for source in with_site:
            with self.subTest(source=source):
                site = SOURCES[source]['site']
                sql = site_rows_query(source, ' WHERE true')
                self.assertTrue(sql.startswith(f"SELECT DISTINCT ON ({site['key']}) {site['key']} AS key, "))
                self.assertIn(f"FROM {site['table']} s WHERE true ORDER BY {site['key']}, s.updated DESC NULLS LAST", sql)
                for column in ('popularity', 'tags', 'nsfw', 'name'):
                    self.assertIn(f' AS {column}', sql)
                self.assertNotIn('%', sql)
        # Tags stored beside the card are merged in after the card's own.
        self.assertIn("|| COALESCE(to_jsonb(r.tags), '[]'::jsonb)", index_rows_query('booru'))
        self.assertIn("|| COALESCE(e.tags, '[]'::jsonb)", index_rows_query('chub', site='x'))
        self.assertNotIn('e.tags', index_rows_query('chub'))

    def test_version_picking(self):
        for source, spec in SOURCES.items():
            with self.subTest(source=source):
                newest = versions_query(source)
                self.assertIn(f"SELECT DISTINCT ON ({spec['key']}) r.ctid AS tid", newest)
                self.assertIn(f"ORDER BY {spec['key']}, r.added DESC NULLS LAST, r.ctid DESC", newest)
                every = versions_query(source, newest=False)
                self.assertNotIn('DISTINCT', every)
                for sql in (newest, every):
                    self.assertTrue(sql.startswith('SELECT array_agg(p.tid::text ORDER BY p.tid) AS tids, '))
                    self.assertNotIn('%', sql)
                self.assertEqual(card_facts_query(source, ' WHERE r.ctid = ANY(%s::tid[])').count('%'), 1)

    def test_key_uses_integer_arithmetic(self):
        sql = index_rows_query('chub')
        self.assertIn('::bigint << 30) | nextval(', sql)
        self.assertNotIn('^', sql)

    def test_functions(self):
        norm = norm_function_sql('x_norm')
        self.assertEqual(norm.count('regexp_replace'), 3)
        self.assertNotIn('%', norm)
        words = words_function_sql()
        self.assertIn('SET enable_seqscan = off', words)
        self.assertIn(f'FROM {INDEX_TABLE} r', words)
        self.assertNotIn('%', words)


class PlannerTest(unittest.TestCase):
    def kinds(self, planner):
        return [kind for kind, _, _ in planner.leaves]

    def test_name_author_tags_are_one_scan(self):
        planner = plan('name:saber (tag:elf OR author:bob) -tag:nsfw author:=x tag:fem*')
        self.assertEqual(self.kinds(planner), ['inline'])
        self.assertEqual(planner.formula, ('bit', 0))
        self.assertFalse(planner.universe or planner.used_checks)
        sql = planner.leaves[0][1]
        self.assertIn('r.tags_arr @> ARRAY[lower(btrim(%s))]', sql)
        self.assertIn('left(lower(btrim(r.author)), 200) = left(lower(btrim(%s)), 200)', sql)
        self.assertIn('NOT COALESCE(', sql)

    def test_content_words_merge_into_one_tsquery(self):
        planner = plan('content:(elf OR fairy) content:dragon -content:maid content:drag*')
        self.assertEqual(self.kinds(planner), ['words'])
        sql, params = planner.leaves[0][1:]
        self.assertEqual(sql.count('plainto_tsquery'), 5)
        self.assertIn('!!(', sql)
        self.assertIn("|| ':*')::tsquery", sql)
        self.assertEqual(params, ['elf', 'fairy', 'dragon', 'maid', 'drag'])

    def test_tags_and_exact_authors_join_the_words(self):
        planner = plan('content:elf tag:fantasy -tag:nsfw author:=bob tag:fem*')
        self.assertEqual(self.kinds(planner), ['words'])
        self.assertEqual(planner.leaves[0][1].count('array_to_tsvector'), 4)
        # ... but a name condition cannot: it gets its own scan.
        planner = plan('content:elf tag:fantasy name:saber')
        self.assertEqual(sorted(self.kinds(planner)), ['inline', 'words'])
        self.assertEqual(planner.formula[0], 'and')

    def test_default_fields(self):
        planner = plan('elf')
        self.assertEqual(sorted(self.kinds(planner)), ['inline', 'words'])
        self.assertEqual(planner.formula[0], 'or')
        planner = plan('elf dragon', fields=('content',))
        self.assertEqual(self.kinds(planner), ['words'])

    def test_negated_words_need_every_card(self):
        planner = plan('-content:elf')
        self.assertTrue(planner.universe)
        self.assertEqual(planner.formula, ('not', ('bit', 0)))
        self.assertFalse(plan('content:dragon -content:elf').universe)
        self.assertTrue(plan('content:dragon OR -content:elf').universe)

    def test_phrases_are_checked_behind_their_words(self):
        planner = plan('content:"long ears"')
        self.assertEqual(self.kinds(planner), ['words'])
        self.assertTrue(planner.used_checks)
        self.assertFalse(planner.can_promote)
        self.assertEqual(planner.checks[0]['params'], ['%long ears%'])
        self.assertEqual(planner.mask_sql(planner.formula, 'lo')[0], '((g.m & 1) <> 0 AND FALSE)')
        self.assertEqual(planner.mask_sql(planner.formula, 'hi')[0], '((g.m & 1) <> 0 AND (g.m & 1) <> 0)')
        full, params = planner.mask_sql(planner.formula, 'full', 'u')
        self.assertIn('CASE WHEN (u.m & 1) <> 0 THEN x.c LIKE lower(%s) ELSE FALSE END', full)
        self.assertEqual(params, ['%long ears%'])
        # Punctuation makes a single word a checked term too.
        self.assertTrue(plan('content:c++').used_checks)
        self.assertFalse(plan('content:elf').used_checks)

    def test_substrings_and_regexes(self):
        # Alone, a substring term cannot be narrowed by anything: it becomes its own scan.
        for query, regex in [('content:*elf*', False), ('content:e?f', False), ('content:a.b', True)]:
            with self.subTest(query=query):
                result = search(query, regex=regex)
                self.assertFalse(result.checks)
                self.assertIn('r.content', result.sql)
        # Next to another condition it is checked afterwards, card by card ...
        planner = plan('tag:rare content:*gryphon*')
        self.assertEqual(self.kinds(planner), ['inline'])
        self.assertTrue(planner.used_checks and planner.can_promote)
        self.assertEqual(planner.checks[0]['params'], ['%gryphon%'])
        result = search('tag:rare content:*gryphon*')
        self.assertTrue(result.checks and result.can_promote)
        # ... unless the caller asks for the substring index, which a long literal can use well.
        result = search('tag:rare content:*gryphon*', promote=True)
        self.assertFalse(result.checks or result.can_promote)
        self.assertEqual(sorted(self.kinds(plan('tag:rare content:*gryphon*', promote=True))), ['inline', 'scan'])
        # A short literal, or no substring index, stays a check either way.
        for options in [dict(query='tag:rare content:*elf*'), dict(query='tag:rare content:*gryphon*', substring_index=False)]:
            result = search(options.pop('query'), promote=True, **options)
            self.assertTrue(result.checks)
            self.assertFalse(result.can_promote)

    def test_selective_patterns(self):
        from search_sql import _selective_glob, _selective_regex
        from search_query import ANY, ONE
        self.assertTrue(_selective_glob(['gryphon']))
        self.assertTrue(_selective_glob(['a', ONE, 'dragon', ANY, 'b']))
        self.assertFalse(_selective_glob(['elf']))
        self.assertFalse(_selective_glob(['!!!!!!']))
        self.assertTrue(_selective_regex('dragon.{0,20}castle'))
        self.assertTrue(_selective_regex('dragons?'))
        self.assertFalse(_selective_regex('elves?'))
        self.assertFalse(_selective_regex('gr[yi]phon'))
        self.assertFalse(_selective_regex('(dragon|castle)'))
        self.assertFalse(_selective_regex(r'\mdrag'))
        self.assertTrue(_selective_regex(r'\mdragon\M'))

    def test_leaf_limit(self):
        query = ' '.join(f'w{i}' for i in range(32))
        with self.assertRaises(QueryError):
            plan(query)
        plan(query, fields=('content',))        # one tsquery, however many words


class StatementTest(unittest.TestCase):
    QUERIES = [
        ('elf', False), ('name:saber tag:x', False), ('content:elf', False), ('content:"long ears"', False),
        ('(a OR tag:b*) -content:"c d" author:e? content:f*', False), ('-content:elf', False),
        ('tag:x content:*elf*', False), ('content:*elf*', False), ('author:=bob content:x -tag:y', False),
        ('tag:^a content:b|c name:d', True), ('content:a.b tag:x', True),
    ]

    def test_placeholders_match_params(self):
        filters = [None, RowFilter(sources=['chub', 'risuai']),
                   RowFilter(sources=['booru'], tokens_min=10, tokens_max=2000, nsfw='hide')]
        for query, regex in self.QUERIES:
            for sort in ('best', 'new', 'old', 'name', 'popular'):
                for row_filter in filters:
                    for promote in (False, True):
                        with self.subTest(query=query, sort=sort, promote=promote):
                            tree = parse(query, regex)
                            result = build_search(
                                tree, ALL_FIELDS, classify(tree), row_filter=row_filter, sort=sort,
                                boost=name_projection(tree, ALL_FIELDS), exact=plain_text(tree),
                                promote=promote)
                            self.assertEqual(result.sql.count('%s'), len(result.params))
                            self.assertNotIn('{', result.sql.replace("'{}'", ''))

    def test_parameter_order(self):
        result = search('name:saber content:"long ears"', row_filter=RowFilter(sources=['chub']),
                        limit=10, offset=20, tags_shown=5, verify_limit=77)
        self.assertEqual(result.params, [
            '%saber%', ['chub'],                # the name scan and its source filter
            'long ears', 'chub', None, None, 0,     # the words of the phrase, source lexeme, function filters
            77, '%long ears%',                  # verification
            5, 10, 20,                          # tags shown, page
        ])

    def test_single_leaf_needs_no_grouping(self):
        result = search('name:saber tag:elf')
        self.assertNotIn('GROUP BY', result.sql)
        self.assertNotIn(WORDS_FUNCTION, result.sql)
        result = search('content:elf tag:x')
        self.assertNotIn('GROUP BY', result.sql)
        self.assertIn(WORDS_FUNCTION, result.sql)
        self.assertIn('bit_or', search('elf').sql)

    def test_source_filter(self):
        result = search('elf', row_filter=RowFilter(sources=['chub', 'booru']))
        self.assertIn('r.source = ANY(%s)', result.sql)
        self.assertIn("&& ((array_to_tsvector(ARRAY['s=' || %s])::text)::tsquery || ", result.sql)
        self.assertEqual(search('elf').sql.count('s='), 0)

    def test_sorting(self):
        self.assertIn('ORDER BY h.k DESC LIMIT', search('elf', sort='new').sql)
        self.assertIn('ORDER BY h.k LIMIT', search('elf', sort='old').sql)
        self.assertIn('lower(s.name) AS o1', search('elf', sort='name').sql)
        self.assertIn('o1 DESC NULLS LAST', search('elf', sort='popular').sql)
        tree = parse('saber alter')
        ranked = build_search(tree, ALL_FIELDS, classify(tree), sort='best',
                              boost=name_projection(tree, ALL_FIELDS), exact=plain_text(tree))
        self.assertIn('exact AS MATERIALIZED', ranked.sql)
        self.assertIn('boost AS MATERIALIZED', ranked.sql)
        self.assertIn('ORDER BY o1, o2, h.k DESC', ranked.sql)
        self.assertIn('saber alter', ranked.params)

    def test_name_projection(self):
        fields = ('name', 'tags')
        self.assertEqual(name_projection(parse('saber tag:x -alter'), fields),
                         ('term', Term('name', 'saber')))
        self.assertEqual(name_projection(parse('saber OR name:rin'), fields),
                         ('or', [('term', Term('name', 'saber')), ('term', Term('name', 'rin'))]))
        self.assertIsNone(name_projection(parse('saber'), ('tags',)))
        self.assertIsNone(name_projection(parse('tag:x content:y'), fields))
        self.assertEqual(plain_text(parse('hatsune miku')), 'hatsune miku')
        self.assertIsNone(plain_text(parse('hatsune OR miku')))
        self.assertIsNone(plain_text(parse('tag:x')))
        self.assertEqual(plain_text(parse_simple('"dark elf" queen')), 'dark elf queen')

    def test_other_statements(self):
        for row_filter in (None, RowFilter(sources=['chub'], nsfw='only')):
            for sort in ('new', 'old', 'name', 'popular', 'best'):
                for sql, params in build_browse(row_filter, sort):
                    self.assertEqual(sql.count('%s'), len(params))
        for field in ('tag', 'author'):
            for text in ('', 'fa', '100%_'):
                sql, params = suggest_query(field, text)
                self.assertEqual(sql.count('%s'), len(params))
        sql, params = classify_query(['a', 'b c'])
        self.assertEqual(sql.count('%s'), len(params))
        self.assertEqual(suggest_query('tag', '100%_')[1][0], r'%100\%\_%')


class LogicTest(unittest.TestCase):
    """The leaves, the mask and the checks must add up to the query itself.

    For random queries and random "cards" (truth values for every condition),
    the generated mask expressions are evaluated and compared with evaluating
    the query directly.
    """

    WORDS = ['elf', 'dragon', 'maid', 'castle', 'the']

    def random_query(self, rnd):
        def term():
            kind = rnd.randrange(11)
            word = rnd.choice(self.WORDS)
            if kind == 0:
                return f'name:{word}'
            if kind == 1:
                return f'tag:{word}'
            if kind == 2:
                return f'author:={word}'
            if kind == 3:
                return f'tag:{word[:2]}*'
            if kind == 4:
                return f'content:"{word} {rnd.choice(self.WORDS)}"'
            if kind == 5:
                return f'content:*{word[1:]}*'
            if kind == 6:
                return f'content:{word}*'
            if kind == 7:
                return f'content:{word}'
            if kind == 8:
                return f'author:{word}'
            return word

        def tree(depth):
            roll = rnd.random()
            if depth == 0 or roll < 0.4:
                return term()
            if roll < 0.6:
                return f'-({tree(depth - 1)})'
            joiner = ' OR ' if rnd.random() < 0.5 else ' '
            return '(' + joiner.join(tree(depth - 1) for _ in range(rnd.randint(2, 3))) + ')'

        return tree(3)

    @staticmethod
    def to_python(sql):
        sql = re.sub(r'\(CASE WHEN (.*?) THEN (.*?) ELSE FALSE END\)', r'((\2) if (\1) else False)', sql)
        sql = re.sub(r'\((?:g|u)\.m & (\d+)\) <> 0', r'((m & \1) != 0)', sql)
        sql = re.sub(r'\((?:g|u)\.m & (\d+)\) = 0', r'((m & \1) == 0)', sql)
        sql = sql.replace('TRUE', 'True').replace('FALSE', 'False')
        return sql.replace(' AND ', ' and ').replace(' OR ', ' or ').replace('NOT (', 'not (')

    def check_order(self, formula):
        if formula[0] == 'chk':
            yield formula[1]
        elif formula[0] == 'not':
            yield from self.check_order(formula[1])
        elif formula[0] in ('and', 'or'):
            for child in formula[1]:
                yield from self.check_order(child)

    def test_random_queries(self):
        rnd = random.Random(3)
        for number in range(1200):
            query = self.random_query(rnd)
            fields = rnd.choice([ALL_FIELDS, ('name', 'author', 'tags'), ('content',), ('name', 'content')])
            promote = rnd.choice([False, False, True, 'all'])
            try:
                planner = plan(query, fields, promote)
            except QueryError:
                continue        # more leaves than fit; covered elsewhere
            lo = self.to_python(planner.mask_sql(planner.formula, 'lo')[0])
            hi = self.to_python(planner.mask_sql(planner.formula, 'hi')[0])
            full = planner.mask_sql(planner.formula, 'full', 'u')[0]
            order = list(self.check_order(planner.formula))
            self.assertEqual(len(re.findall(r'x\.c (?:LIKE lower\(%s\)|~\* %s)', full)), len(order))
            pieces = re.split(r'x\.c (?:LIKE lower\(%s\)|~\* %s)', full)
            full = self.to_python(''.join(piece + (f'chk[{order[i]}]' if i < len(order) else '')
                                          for i, piece in enumerate(pieces)))

            for _ in range(40):
                inline = {}
                words = [rnd.random() < 0.5 for _ in planner.words]
                checks = [rnd.random() < 0.5 and (c['guard'] is None or words[c['guard']])
                          for c in planner.checks]

                def value(node):
                    kind = node[0]
                    if kind in ('I', 'D'):
                        return inline.setdefault(node[1], rnd.random() < 0.5)
                    if kind == 'X':
                        return words[node[1]]
                    if kind == 'C':
                        return checks[node[1]]
                    if kind == 'not':
                        return not value(node[1])
                    results = [value(child) for child in node[1]]
                    return all(results) if kind == 'and' else any(results)

                expected = value(planner.expanded)
                mask = sum(1 << bit for bit, node in enumerate(planner.leaf_nodes) if value(node))
                scope = {'m': mask, 'chk': checks}
                certain, possible = eval(lo, scope), eval(hi, scope)
                returned = mask != 0 or planner.universe
                answer = returned and (certain or (possible and eval(full, scope)))
                context = f'query {query!r} fields={fields} promote={promote} mask={mask}'
                self.assertEqual(answer, expected, context)
                if returned:
                    self.assertTrue(not certain or expected, 'certain but wrong: ' + context)
                    self.assertTrue(possible or not expected, 'ruled out but matches: ' + context)


if __name__ == '__main__':
    unittest.main()
