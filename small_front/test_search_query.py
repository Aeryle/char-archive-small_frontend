"""Tests for the search query language (no database needed).

Run from this directory with:  python -m unittest
"""

import random
import unittest

from search_query import (
    ANY, ONE, QueryError, Term, as_regex, conjoin, iter_terms, normalize, normalize_fields,
    parse, parse_simple, to_text,
)


def t(text, field=None, glob=None, regex=False):
    return ('term', Term(field, text, glob, regex))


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
        self.assertTrue(parse('sab*')[1].wildcards)
        self.assertEqual(parse('tag:*'), t('*', 'tags', (ANY,)))

    def test_exact(self):
        self.assertEqual(parse('name:=saber'), t('saber', 'name', ('saber',)))
        self.assertEqual(parse('author:="Some Name"'), t('Some Name', 'author', ('Some Name',)))
        self.assertEqual(parse('author:(="a b" OR =c)'),
                         ('or', [t('a b', 'author', ('a b',)), t('c', 'author', ('c',))]))
        self.assertEqual(parse('-=and'), ('not', t('and', glob=('and',))))
        self.assertFalse(parse('name:=saber')[1].wildcards)
        # A lone "=" and "= x" are ordinary text.
        self.assertEqual(parse('a = b'), ('and', [t('a'), t('='), t('b')]))

    def test_parentheses_inside_a_word(self):
        self.assertEqual(parse('Saber(Alter) x'), ('and', [t('Saber(Alter)'), t('x')]))
        self.assertEqual(parse('(Saber(Alter))'), t('Saber(Alter)'))

    def test_regex_mode_keeps_pattern_verbatim(self):
        self.assertEqual(parse(r'name:^sab(er|le)\d+$', regex=True),
                         t(r'^sab(er|le)\d+$', 'name', regex=True))
        self.assertEqual(parse(r'"a\s+b|c\"d\\"', regex=True), t(r'a\s+b|c"d\\', regex=True))
        self.assertEqual(parse('a.*b OR c?', regex=True),
                         ('or', [t('a.*b', regex=True), t('c?', regex=True)]))
        self.assertEqual(parse('=a', regex=True), t('=a', regex=True))

    def test_errors(self):
        for query in ['(a OR b', 'a)', 'a AND', 'OR a', 'a AND OR b', '()', '"abc', 'tag:""',
                      'a ' * 41, '(' * 21 + 'a' + ')' * 21, 'x' * 2001]:
            with self.subTest(query=query[:20]):
                with self.assertRaises(QueryError):
                    parse(query)

    def test_error_positions(self):
        for query, position in [('(a OR b', 1), ('a AND', 5), ('a)', 2), ('x "abc', 3), ('a OR OR b', 6)]:
            with self.subTest(query=query):
                with self.assertRaises(QueryError) as caught:
                    parse(query)
                self.assertEqual(caught.exception.position, position)

    def test_normalize_fields(self):
        self.assertEqual(normalize_fields(None), ('name', 'author', 'tags'))
        self.assertEqual(normalize_fields('content, tag,bogus'), ('tags', 'content'))
        self.assertEqual(normalize_fields('bogus'), ('name', 'author', 'tags'))


class SimpleModeTest(unittest.TestCase):
    def test_words_and_phrases(self):
        self.assertEqual(parse_simple('elf fairy'), ('and', [t('elf'), t('fairy')]))
        self.assertEqual(parse_simple('"dark elf" -alter -"long ears"'),
                         ('and', [t('dark elf'), ('not', t('alter')), ('not', t('long ears'))]))
        self.assertEqual(parse_simple('sab*'), t('sab*', glob=('sab', ANY)))

    def test_nothing_else_is_special(self):
        self.assertEqual(parse_simple('to be or not'), ('and', [t('to'), t('be'), t('or'), t('not')]))
        self.assertEqual(parse_simple('tag:elf (x) who? =y'),
                         ('and', [t('tag:elf'), t('(x)'), t('who?'), t('=y')]))
        self.assertEqual(parse_simple('semi-colon'), t('semi-colon'))

    def test_never_a_syntax_error(self):
        self.assertEqual(parse_simple('"unfinished phrase'), t('unfinished phrase'))
        self.assertEqual(parse_simple('((( a AND'), ('and', [t('a'), t('AND')]))
        # Punctuation on its own is dropped, unless it is quoted.
        self.assertEqual(parse_simple('Fate - Saber & *** "!!"'),
                         ('and', [t('Fate'), t('Saber'), t('!!')]))
        self.assertIsNone(parse_simple(' - "" '))

    def test_field(self):
        self.assertEqual(parse_simple('elf -"she said"', field='content'),
                         ('and', [t('elf', 'content'), ('not', t('she said', 'content'))]))


class TreeTest(unittest.TestCase):
    def test_normalize(self):
        tree = ('and', [t('a'), ('and', [t('b'), ('not', ('not', t('c')))]), ('or', [t('d')])])
        self.assertEqual(normalize(tree), ('and', [t('a'), t('b'), t('c'), t('d')]))

    def test_conjoin(self):
        self.assertIsNone(conjoin([None, None]))
        self.assertEqual(conjoin([None, t('a')]), t('a'))
        self.assertEqual(conjoin([parse('a b'), None, parse('c OR d')]),
                         ('and', [t('a'), t('b'), ('or', [t('c'), t('d')])]))

    def test_iter_terms(self):
        self.assertEqual([term.text for term in iter_terms(parse('a -(b OR tag:c)'))], ['a', 'b', 'c'])


class ToTextTest(unittest.TestCase):
    def test_examples(self):
        for text in ['elf fairy', '(elf OR fairy) tag:fantasy -name:alter', 'content:"long ears"',
                     'author:="Some Name"', 'name:=saber', 'tag:sab* name:s?b', '-(a OR b) c',
                     '"and" "a b" tag:x:y', 'tag:*', '"who?"', 'a OR (b c)']:
            with self.subTest(text=text):
                self.assertEqual(to_text(parse(text)), text)

    def test_quoting(self):
        self.assertEqual(to_text(t('and')), '"and"')
        self.assertEqual(to_text(t('tag:x')), '"tag:x"')
        self.assertEqual(to_text(t('a "b" \\')), r'"a \"b\" \\"')
        self.assertEqual(to_text(t('-x')), '"-x"')
        self.assertEqual(to_text(('not', t('-x'))), '-"-x"')
        self.assertEqual(to_text(t('dark elf', 'tags')), 'tag:"dark elf"')

    def test_literals_as_regex(self):
        tree = parse('tag:"dark elf" author:="A.B" name:sab* content:elf name:x')
        self.assertEqual(to_text(tree, regex=True),
                         r'tag:"^dark elf$" author:^A\.B$ name:^sab.*$ content:\melf\M name:x')
        self.assertEqual(as_regex(Term('name', 'a+b')), Term('name', r'a\+b', None, True))

    def test_round_trip(self):
        rnd = random.Random(7)
        words = ['elf', 'dark elf', 'and', 'OR', 'tag:x', 'a"b', 'c\\d', '(x)', 'Saber(Alter)', '-neg',
                 '!bang', '=eq', 'who?', '*star', 'é', 'x y)', 'not', '&', "it's", ' lead', 'a  b']
        patterns = ['^a.*z$', 'a|b', '(x|y)+', 'sab(er|le)\\d+', 'a b', '\\mfoo\\M', '[a-z]{2,}', 'x"y']
        pieces = [ANY, ONE, 'ab', 'c(d', 'x?y', '-z', 'q*']

        def term(regex):
            field = rnd.choice([None, 'name', 'author', 'tags', 'content'])
            if regex:
                return t(rnd.choice(patterns), field, regex=True)
            roll = rnd.random()
            text = rnd.choice(words)
            if roll < 0.2:
                return t(text, field, (text,))
            if roll < 0.4:
                glob = []
                for piece in (rnd.choice(pieces) for _ in range(rnd.randint(1, 3))):
                    if piece is ANY and glob and glob[-1] is ANY:
                        continue
                    if isinstance(piece, str) and glob and isinstance(glob[-1], str):
                        glob[-1] += piece
                    else:
                        glob.append(piece)
                if not any(piece is ANY or piece is ONE for piece in glob):
                    glob.append(ANY)
                shown = ''.join('*' if p is ANY else '?' if p is ONE else p for p in glob)
                return t(shown, field, tuple(glob))
            return t(text, field)

        def tree(depth, regex):
            roll = rnd.random()
            if depth == 0 or roll < 0.4:
                return term(regex)
            if roll < 0.55:
                return ('not', tree(depth - 1, regex))
            return (rnd.choice(['and', 'or']), [tree(depth - 1, regex) for _ in range(rnd.randint(2, 3))])

        for regex in (False, True):
            for _ in range(1500):
                node = normalize(tree(3, regex))
                text = to_text(node)
                with self.subTest(text=text, regex=regex):
                    self.assertEqual(normalize(parse(text, regex)), node)


if __name__ == '__main__':
    unittest.main()
