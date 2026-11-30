"""Tests for the search query parser and SQL generator.

Run from this directory with:  python -m unittest test_search_query
"""

import unittest

from search_query import (
    ANY, ONE, SOURCES, QueryError, Term,
    build_search_query, build_source_query, normalize_fields, parse,
)


def t(text, field=None, glob=None):
    return ('term', Term(field, text, glob))


class ParseTest(unittest.TestCase):
    def test_empty(self):
        self.assertIsNone(parse(''))
        self.assertIsNone(parse('   '))

    def test_implicit_and(self):
        self.assertEqual(parse('elf fairy'), ('and', [t('elf'), t('fairy')]))

    def test_boolean_examples(self):
        self.assertEqual(
            parse('(TagA OR TagB) AND (TagC or TagD)'),
            ('and', [('or', [t('TagA'), t('TagB')]), ('or', [t('TagC'), t('TagD')])]))
        self.assertEqual(parse('TagA OR TagB'), ('or', [t('TagA'), t('TagB')]))
        self.assertEqual(
            parse('TagA AND (TagC OR TagD)'),
            ('and', [t('TagA'), ('or', [t('TagC'), t('TagD')])]))

    def test_and_binds_tighter_than_or(self):
        self.assertEqual(parse('a b OR c'), ('or', [('and', [t('a'), t('b')]), t('c')]))
        self.assertEqual(parse('a | b & c'), ('or', [t('a'), ('and', [t('b'), t('c')])]))

    def test_negation(self):
        self.assertEqual(parse('-elf'), ('not', t('elf')))
        self.assertEqual(parse('NOT elf'), ('not', t('elf')))
        self.assertEqual(parse('!(a OR b)'), ('not', ('or', [t('a'), t('b')])))
        self.assertEqual(parse('not not elf'), t('elf'))
        self.assertEqual(parse('semi-colon'), t('semi-colon'))

    def test_fields(self):
        self.assertEqual(parse('tag:elf'), t('elf', 'tags'))
        self.assertEqual(parse('Tags:elf creator:bob'), ('and', [t('elf', 'tags'), t('bob', 'author')]))
        self.assertEqual(parse('content:"long ears"'), t('long ears', 'content'))
        # Unknown prefixes and a prefix without a value are ordinary text.
        self.assertEqual(parse('Re:Zero'), t('Re:Zero'))
        self.assertEqual(parse('tag: elf'), ('and', [t('tag:'), t('elf')]))

    def test_field_group(self):
        self.assertEqual(
            parse('tag:(elf OR -name:bob)'),
            ('or', [t('elf', 'tags'), ('not', t('bob', 'name'))]))

    def test_quotes(self):
        self.assertEqual(parse('"dark elf" OR "and"'), ('or', [t('dark elf'), t('and')]))
        self.assertEqual(parse(r'"say \"hi\" a\\b"'), t('say "hi" a\\b'))
        self.assertEqual(parse('"what?*"'), t('what?*'))

    def test_wildcards(self):
        self.assertEqual(parse('sab*'), t('sab*', glob=('sab', ANY)))
        self.assertEqual(parse('s?b**r'), t('s?b**r', glob=('s', ONE, 'b', ANY, 'r')))
        self.assertEqual(parse(r'who\?'), t('who?'))

    def test_parentheses_inside_a_word(self):
        self.assertEqual(parse('Saber(Alter) x'), ('and', [t('Saber(Alter)'), t('x')]))
        self.assertEqual(parse('(Saber(Alter))'), t('Saber(Alter)'))

    def test_regex_mode_keeps_pattern_verbatim(self):
        self.assertEqual(parse(r'name:^sab(er|le)\d+$', regex=True), t(r'^sab(er|le)\d+$', 'name'))
        self.assertEqual(parse(r'"a\s+b|c\"d\\"', regex=True), t(r'a\s+b|c"d\\'))
        self.assertEqual(parse('a.*b OR c?', regex=True), ('or', [t('a.*b'), t('c?')]))

    def test_errors(self):
        for query in ['(a OR b', 'a)', 'a AND', 'OR a', 'a AND OR b', '()', '"abc', 'tag:""',
                      'a ' * 41, '(' * 21 + 'a' + ')' * 21, 'x' * 2001]:
            with self.subTest(query=query[:20]):
                with self.assertRaises(QueryError):
                    parse(query)

    def test_normalize_fields(self):
        self.assertEqual(normalize_fields(None), ('name', 'author', 'tags'))
        self.assertEqual(normalize_fields('content, tag,bogus'), ('tags', 'content'))
        self.assertEqual(normalize_fields('bogus'), ('name', 'author', 'tags'))


class SqlTest(unittest.TestCase):
    def build(self, query, source='chub', fields=('name', 'author', 'tags'), regex=False):
        return build_source_query(source, parse(query, regex), fields, regex)

    def test_placeholders_match_params(self):
        for query, regex in [('elf', False), ('(a OR tag:b*) -content:"c d" author:e?', False),
                             ('tag:^a content:b|c name:d', True)]:
            for source in SOURCES:
                with self.subTest(query=query, source=source):
                    sql, params = self.build(query, source, ('name', 'author', 'tags', 'content'), regex)
                    self.assertEqual(sql.count('%s'), len(params))
                    self.assertNotIn('{d}', sql)
                    self.assertNotIn('{c}', sql)

    def test_plain_columns_do_not_read_the_card_for_filtering(self):
        sql, params = self.build('name:saber author:bob')
        self.assertNotIn('LATERAL', sql)
        self.assertEqual(params, ['%saber%', '%bob%'])

    def test_like_special_characters_are_escaped(self):
        _, params = self.build(r'name:100%_a\b')
        self.assertEqual(params, [r'%100\%\_ab%'])
        _, params = self.build('name:"100%_"')
        self.assertEqual(params, [r'%100\%\_%'])

    def test_wildcard_matches_whole_value(self):
        sql, params = self.build('name:sab*_?')
        self.assertIn('btrim(r.name) ILIKE %s', sql)
        self.assertEqual(params, [r'sab%\__'])

    def test_content_matches_anywhere(self):
        sql, params = self.build('content:a*b')
        self.assertIn('AS c(content)', sql)
        self.assertIn('COLLATE "C"', sql)
        self.assertEqual(params, ['%a%b%'])
        sql, _ = self.build('content:é')
        self.assertNotIn('COLLATE "C"', sql)

    def test_tag_pattern(self):
        _, params = self.build('tag:"C++ (x)"')
        self.assertEqual(params, [r'$[*] ? (@ like_regex "^\\s*C\\+\\+ \\(x\\)\\s*$" flag "i")'])
        _, params = self.build('tag:a*b?')
        self.assertEqual(params, [r'$[*] ? (@ like_regex "^\\s*a.*b.\\s*$" flag "i")'])
        _, params = self.build('tag:^a"b', regex=True)
        self.assertEqual(params, [r'$[*] ? (@ like_regex "^a\"b" flag "i")'])

    def test_regex_uses_regex_operator(self):
        sql, params = self.build('name:^a.*z$', regex=True)
        self.assertIn('r.name ~* %s', sql)
        self.assertEqual(params, ['^a.*z$'])

    def test_missing_field_on_a_source(self):
        sql, params = self.build('author:bob', source='generic')
        self.assertTrue(sql.endswith('WHERE FALSE'))
        self.assertEqual(params, [])

    def test_negation_is_null_safe(self):
        sql, _ = self.build('-name:bob')
        self.assertIn('NOT COALESCE(r.name ILIKE %s, FALSE)', sql)

    def test_union_keeps_param_order(self):
        sql, params = build_search_query(parse('name:a tag:b'), ['chub', 'generic'])
        self.assertEqual(sql.count(' UNION ALL '), 1)
        self.assertEqual(sql.count('%s'), len(params))
        self.assertEqual(params[0], '%a%')
        self.assertEqual(params[2], '%a%')


if __name__ == '__main__':
    unittest.main()
