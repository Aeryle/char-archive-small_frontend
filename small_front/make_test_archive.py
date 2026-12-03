"""Create a synthetic character archive for development and tests.

Fills an EMPTY database with tables shaped like the real archive's (the columns
are those of the real database; V1 and V2 cards, several stored versions of a
card, site tables with download counters and tags, missing fields, odd tags,
CJK text, one unreadable row, ...) so the index build and the search can be
exercised without the real data:

    python make_test_archive.py --cards 20000        # uses the DB_* environment variables

Each generated card also carries the values the search index is expected to
hold for it (`expect`), which test_search_db.py compares searches against.
"""

import argparse
import hashlib
import itertools
import json
import random
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from psycopg2.extras import execute_values

COMMON = ('the and you she her his was with said for that not are but had have this from they will '
          'one all would there their what out about who get which when make can like time just him '
          'know take people into year your good some could them see other than then now look only '
          'come its over think also back after use two how our work first well way even new want '
          'because any these give day most us').split()
TOPICS = ('elf elves fairy dragon maid castle sword magic girl boy queen king knight witch demon angel '
          'vampire wolf cat fox school teacher student nurse doctor robot android pirate ninja samurai '
          'princess prince forest tavern dungeon kingdom empire village city ocean island mountain '
          'long ears dark light fire ice shadow moon star night summer winter love hate fear hope '
          'adventure fantasy romance horror comedy drama mystery anime game original human female male '
          'tsundere yandere kuudere dominant shy cheerful saber alter rin miku hatsune').split()
SYLLABLES = ('ka zo ri mel tor vin sha lu ne ba dro fen gil har ix jor kel lom mor nar oth pel qua '
             'ras sel tun ul vor wyn xan yor zel').split()
TAGS = ('female male fantasy oc anime game nsfw sfw romance adventure elf human monster girl '
        'dominant submissive tsundere yandere scenario rpg furry horror comedy slice of life '
        'fate vocaloid genshin original character multiple characters dark elf magic school').split()
MULTI_TAGS = ['slice of life', 'dark elf', 'original character', 'multiple characters', 'monster girl']
SITE_TAGS = ['NSFW', 'Female', 'Male', 'Roleplay', 'site only', 'English', 'Fantasy']
AUTHORS = ['anon', 'Anonymous', 'saberfan', 'Lore Master', 'night_owl', 'Mira', 'x_Dragon_x',
           'bob', 'Bob Ross', 'the-archivist', 'カード職人', 'elfwatcher']
SOURCE_SHARES = (('chub', 55), ('char_tavern', 12), ('risuai', 12), ('generic', 8),
                 ('booru', 5), ('webring', 4), ('nyaime', 4))

# The site's own table about a card: (table, key column, JSON column, download counter, tags, own NSFW flag)
SITES = {
    'chub': ('chub_character', 'id', 'data', 'starCount', 'topics', 'nsfw_image'),
    'char_tavern': ('char_tavern_character', 'path', 'data', 'downloads', 'tags', 'isNSFW'),
    'risuai': ('risuai_character', 'id', 'node', 'download', 'tags', None),
    'nyaime': ('nyaime_character', 'id', 'node', 'downloads', 'tags', None),
}

# The columns of the real archive. No keys or indexes on purpose: the index
# build must not depend on them. generic_character_def.definition is json
# (jsonb in the real archive) so that one row can be made unreadable.
DDL = """
CREATE TABLE chub_character_def (author text, name text, id integer, full_path text, definition jsonb,
    raw bytea, image_hash text, original_card_hash text, added timestamptz, source text, metadata jsonb,
    increment integer);
CREATE TABLE chub_character (author text, name text, id integer, data jsonb, chats jsonb, ratings jsonb,
    updated timestamptz, added timestamptz, source text, metadata jsonb, hidden boolean);
CREATE TABLE generic_character_def (card_data_hash text, name text, definition json, raw bytea,
    image_hash text, summary text, tagline text, added timestamptz, metadata jsonb, source text,
    source_url text, hidden boolean, increment integer);
CREATE TABLE booru_character_def (author text, name text, id text, definition jsonb, raw bytea,
    comments jsonb, tags text[], image_hash text, tagline text, summary text, metadata jsonb,
    created timestamptz, added timestamptz, source text, hidden boolean);
CREATE TABLE webring_character_def (card_data_hash text, name text, author text, definition jsonb,
    raw bytea, image_hash text, tagline text, summary text, added timestamptz, metadata jsonb,
    source text, source_url text, hidden boolean, increment integer);
CREATE TABLE char_tavern_character_def (author text, name text, path text, definition jsonb, raw bytea,
    image_hash text, original_card_hash text, added timestamptz, metadata jsonb, increment bigint);
CREATE TABLE char_tavern_character (author text, name text, path text, data jsonb, reviews jsonb,
    updated timestamptz, metadata jsonb);
CREATE TABLE risuai_character_def (author text, name text, id text, definition jsonb, raw bytea,
    image_hash text, original_card_hash text, metadata jsonb, added timestamptz, source text,
    increment integer);
CREATE TABLE risuai_character (author text, name text, id text, node jsonb, comments jsonb, metadata jsonb,
    added timestamptz, updated timestamptz, source text, hidden boolean);
CREATE TABLE nyaime_character_def (author text, name text, id integer, definition jsonb, raw bytea,
    image_hash text, original_card_hash text, metadata jsonb, added timestamptz, source text,
    increment integer);
CREATE TABLE nyaime_character (author text, name text, id integer, node jsonb, metadata jsonb,
    added timestamptz, updated timestamptz, source text, hidden boolean);
CREATE TABLE hidden ("table" text, id text);
"""

CONTENT_KEYS = ('description', 'personality', 'scenario', 'first_mes', 'mes_example', 'creator_notes',
                'system_prompt', 'post_history_instructions')
LEGACY_KEYS = ('char_persona', 'world_scenario', 'char_greeting', 'example_dialogue')


class Generator:
    def __init__(self, seed=1):
        self.rnd = random.Random(seed)
        rnd = self.rnd
        rare = [''.join(rnd.choice(SYLLABLES) for _ in range(rnd.randint(2, 4))) for _ in range(4000)]
        # Words that the text-search parser would not keep whole are of no use in tests.
        self.vocab = COMMON + TOPICS + [w for w in rare if not w[0].isdigit()]
        self.cumulative = list(itertools.accumulate(1.0 / (rank + 3) for rank in range(len(self.vocab))))
        self.start = datetime(2023, 1, 1, tzinfo=timezone.utc)
        self.serial = 0

    def words(self, count):
        return self.rnd.choices(self.vocab, cum_weights=self.cumulative, k=count)

    def sentence(self):
        rnd = self.rnd
        words = self.words(rnd.randint(4, 18))
        roll = rnd.random()
        if roll < 0.10:
            words.insert(rnd.randrange(len(words)), '{{user}}')
        elif roll < 0.18:
            words.insert(rnd.randrange(len(words)), "{{char}}'s")
        elif roll < 0.24:
            words.insert(rnd.randrange(len(words)), rnd.choice(["don't", "it's", 'half-elf', 'well-known']))
        elif roll < 0.28:
            words.insert(rnd.randrange(len(words)), str(rnd.randint(1, 3000)))
        text = ' '.join(words)
        text = text[0].upper() + text[1:]
        roll = rnd.random()
        if roll < 0.08:
            return f'"{text}," she said.'
        if roll < 0.12:
            return f'“{text}” — he replied…'
        if roll < 0.16:
            return f'*{text}*'
        return text + rnd.choice(['.', '.', '.', '!', '?'])

    def text(self, sentences):
        rnd = self.rnd
        parts = []
        for _ in range(sentences):
            parts.append(self.sentence())
            parts.append(rnd.choice([' ', ' ', ' ', '\n', '\n\n']))
        return ''.join(parts).strip()

    def tags(self):
        rnd = self.rnd
        tags = rnd.sample(TAGS, rnd.randint(1, 7))
        if rnd.random() < 0.3:
            tags.append(rnd.choice(MULTI_TAGS))
        if rnd.random() < 0.2:
            tags.append(''.join(rnd.choice(SYLLABLES) for _ in range(2)))
        return tags

    def site_row(self, source, tags):
        """What the site's own table says about a card (None: the site has no row for it)."""
        rnd = self.rnd
        if source not in SITES or rnd.random() < 0.08:
            return None
        own = [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []
        roll = rnd.random()
        if roll < 0.55:
            site_tags = own
        elif roll < 0.9:
            site_tags = own + rnd.sample(SITE_TAGS, rnd.randint(1, 2))
        else:
            site_tags = None            # the site lists no tags
        return {'downloads': int(rnd.paretovariate(1.1)) - 1, 'tags': site_tags, 'nsfw': rnd.random() < 0.3}

    def card(self, source=None, size=None):
        """One ordinary card: its stored versions, the newest first."""
        rnd = self.rnd
        self.serial += 1
        if source is None:
            source = rnd.choices([s for s, _ in SOURCE_SHARES], [w for _, w in SOURCE_SHARES])[0]
        if size is None:
            size = rnd.choice([2, 3, 5, 8, 12, 20, 30, 45])
        name = ' '.join(w.capitalize() for w in rnd.sample(TOPICS + self.vocab[-200:], rnd.randint(1, 3)))
        data = {
            'name': name,
            'description': self.text(size * 2),
            'personality': self.text(max(1, size // 3)),
            'scenario': self.text(max(1, size // 3)),
            'first_mes': self.text(size),
            'mes_example': self.text(size),
            'creator': rnd.choice(AUTHORS),
            'tags': self.tags(),
        }
        if rnd.random() < 0.4:
            data['creator_notes'] = self.text(2)
        if rnd.random() < 0.2:
            data['system_prompt'] = self.text(2)
        if rnd.random() < 0.3:
            data['alternate_greetings'] = [self.text(rnd.randint(1, size)) for _ in range(rnd.randint(1, 3))]
        if rnd.random() < 0.1:
            del data['tags']            # the card names no tags; the site may still list some

        author = rnd.choice(AUTHORS)
        kw = {'author': author, 'name': name}
        if source == 'char_tavern':
            kw['key'] = f"{author.lower().replace(' ', '_')}/{name.lower().replace(' ', '-')}-{self.serial}"
            if rnd.random() < 0.15:
                kw['author'] = None
        if source in ('char_tavern', 'risuai', 'nyaime'):
            # The table's name is the card's, a title of the site's own, or missing.
            roll = rnd.random()
            kw['name'] = None if roll < 0.25 else f'{name} (site title)' if roll < 0.5 else name
        if source == 'booru' and rnd.random() < 0.7:
            kw['table_tags'] = rnd.sample(TAGS, rnd.randint(1, 3)) + rnd.sample(SITE_TAGS, 1)
        if rnd.random() < 0.03:
            kw['metadata'] = None

        newest = self.record(source, data, site=self.site_row(source, data.get('tags')), **kw)
        rows = [newest]
        if source in SITES and rnd.random() < 0.15:
            kw['key'] = newest['id']
            for age in range(1, rnd.randint(1, 2) + 1):
                older = dict(data, description=self.text(size), first_mes=self.text(max(1, size // 2)))
                rows.append(self.record(source, older, site=newest['site'], superseded=True,
                                        added=newest['added'] - timedelta(days=age * rnd.randint(1, 90)), **kw))
        return rows

    def record(self, source, data, author=None, name=None, v1=False, tagline=None, added='auto',
               raw_definition=None, key=None, site=None, table_tags=None, metadata='auto', superseded=False):
        """Wrap card data into a row of the given source and work out what the index should hold.

        `author` and `name` are the table's columns, `site` the card's row in the
        site's own table, `table_tags` the booru table's tags column.
        """
        rnd = self.rnd
        serial = self.serial
        if added == 'auto':
            added = self.start + timedelta(seconds=rnd.randint(0, 86400 * 900))
        definition = dict(data) if v1 else {'spec': 'chara_card_v2', 'spec_version': '2.0', 'data': data}
        row = {'source': source, 'definition': definition, 'raw_definition': raw_definition,
               'added': added, 'author': author, 'name': name, 'tagline': tagline,
               'site': site, 'table_tags': table_tags, 'superseded': superseded}
        creator = (data.get('creator') or '').strip() or None
        if source in ('chub', 'nyaime'):
            row['id'] = key if key is not None else serial
        elif source == 'booru':
            row['id'] = key or f'+pygmalion{serial}'
        elif source == 'risuai':
            row['id'] = key or hashlib.md5(f'risu{serial}'.encode()).hexdigest()[:16]
        elif source == 'char_tavern':
            slug = (name or 'card').lower().replace(' ', '-')
            row['id'] = key or f"{(author or 'anon').lower().replace(' ', '_')}/{slug}-{serial}"
        else:
            row['id'] = key or hashlib.sha256(f'{source}{serial}'.encode()).hexdigest()

        card_name = data.get('name').strip(' ') if isinstance(data.get('name'), str) else ''
        column_name = (name or '').strip(' ')
        column_author = (author or '').strip(' ')
        if source == 'char_tavern':
            path = row['id']
            owner = path.split('/')[0] if path.find('/') > 0 else None
            expect_name = column_name or card_name or path
            expect_author = column_author or owner or ''
            author_search = column_author or owner
        elif source in ('risuai', 'nyaime'):
            expect_name, expect_author, author_search = (column_name or card_name or author), author, author
        elif source == 'generic':
            expect_name, expect_author, author_search = name, creator or '', creator
        else:
            expect_name, expect_author, author_search = name, author, author

        parts = [data.get(k) for k in CONTENT_KEYS]
        greetings = data.get('alternate_greetings')
        if isinstance(greetings, list):
            parts.append('\n'.join(str(g) for g in greetings) if greetings else None)
        else:
            parts.append(greetings)
        parts += [data.get(k) for k in LEGACY_KEYS]
        if source in ('generic', 'webring'):
            parts.append(tagline)
        content = '\n'.join(p for p in parts if p is not None).lower()

        if metadata == 'auto':
            metadata = {'totalTokens': len(content) // 4, 'safety': {'bad_shit': {}, 'categories': {}}}
            if source == 'booru':
                metadata['safe'] = 'safe'
        row['metadata'] = metadata
        row['expect'] = {
            'source': source, 'id': str(row['id']),
            'name': (expect_name or '').strip() if expect_name is not None else None,
            'author': expect_author,
            'author_search': author_search.strip() if author_search else None,
            'tags': expected_tags(data.get('tags'), table_tags, site and site.get('tags')),
            'content': content,
            'added': added,
            'tokens': expected_count(metadata.get('totalTokens'), 2147483647) if isinstance(metadata, dict) else None,
            'popularity': expected_count(site.get('downloads'), 10 ** 15) if site else None,
        }
        return row

    def specials(self):
        """Cards that exercise the edges of the index build."""
        cards = []

        def special(source, data, **kw):
            self.serial += 1
            cards.append(self.record(source, data, **kw))
            return cards[-1]

        base = {'name': 'Edge', 'creator': 'edgecase', 'first_mes': 'Hello there.'}
        # Scripts without word spacing, emoji and typographic punctuation
        special('risuai', dict(base, name='魔法使いの少女', description='彼女は静かに微笑んだ。魔法使いの少女は森に住んでいる。',
                               tags=['魔法', 'Fantasy']), author='カード職人')
        special('risuai', dict(base, name='마법사', description='마법사는 학교에 다닌다. 그녀는 고양이를 좋아한다.',
                               tags=['korean']), author='Mira')
        special('chub', dict(base, name='魔法学院', description='她在魔法学院学习。 The elf studies magic here.',
                             tags=['chinese', 'elf']), author='anon', name='魔法学院')
        special('chub', dict(base, name='Emoji Queen', description='She loves cats😀dogs ★stars♥ and “fancy quotes” — truly…',
                             tags=['emoji']), author='bob', name='Emoji Queen')
        special('chub', dict(base, name='Punctuation', description="The half-elf's C++ skills; don’t stop/go. End.She said e-mail@x.com!",
                             tags=['punct']), author='bob', name='Punctuation')
        # Names for the ranking test
        special('chub', dict(base, name='Saber', description='The one and only.'), author='saberfan', name='Saber')
        special('chub', dict(base, name='Saber Alter', description='The other one.'), author='saberfan', name='Saber Alter')
        # V1 card (fields at the top level) and the legacy field names
        special('generic', dict(base, name='Version One', description='A unicorn of the old format.',
                                tags=['v1', 'unicorn']), v1=True, name='Version One')
        special('webring', {'name': 'Legacy Fields', 'char_persona': 'A gryphon persona.',
                            'world_scenario': 'An ancient gryphon nest.', 'char_greeting': 'Greetings, traveller.',
                            'example_dialogue': 'Example of gryphon speech.'}, v1=True,
                author='Lore Master', name='Legacy Fields', tagline='A webring tagline about hippogriffs.')
        # Tags in every shape
        special('chub', dict(base, name='Tag String', tags='Alpha, beta ,  GAMMA delta,,alpha'),
                author='bob', name='Tag String')
        special('chub', dict(base, name='Tag Mess', tags=['  Spaced  ', 'Dup', 'dup', 'TAB\there', 5, None,
                                                           {'a': 1}, '', 'x' * 150, 'ok tag']),
                author='bob', name='Tag Mess')
        special('chub', dict(base, name='No Tags'), author='bob', name='No Tags')
        special('chub', dict(base, name='Null Tags', tags=None), author='bob', name='Null Tags')
        special('chub', dict(base, name='Object Tags', tags={'not': 'a list'}), author='bob', name='Object Tags')
        # Tags that only the site, or the table beside the card, knows about
        special('chub', dict(base, name='Site Tags', tags=['Own Tag', 'shared']), author='bob', name='Site Tags',
                site={'downloads': 7, 'tags': ['Shared', ' Site Extra ', 9, None, 'own tag'], 'nsfw': True})
        special('risuai', dict(base, name='Site Tags Only'), author='Mira', name='Site Tags Only',
                site={'downloads': 3, 'tags': ['Only On Site']})
        special('nyaime', dict(base, name='Site Tag String', tags=['kept']), author='Mira', name='Site Tag String',
                site={'downloads': 2, 'tags': 'not, an, array'})
        special('booru', {'name': 'Booru Tags', 'description': 'A booru sphinx.'}, v1=True, author='saberfan',
                name='Booru Tags', table_tags=['Table Tag', 'sphinx', 'Table Tag'])
        # Download counters and token counts in every shape
        special('chub', dict(base, name='Popular'), author='bob', name='Popular',
                site={'downloads': 123456, 'tags': [], 'stale': {'downloads': 5, 'tags': ['stale tag']}})
        special('chub', dict(base, name='Counter Float'), author='bob', name='Counter Float', site={'downloads': 3.7})
        special('chub', dict(base, name='Counter Negative'), author='bob', name='Counter Negative', site={'downloads': -4})
        special('chub', dict(base, name='Counter Text'), author='bob', name='Counter Text', site={'downloads': '12'})
        special('chub', dict(base, name='Counter Missing'), author='bob', name='Counter Missing', site={})
        special('chub', dict(base, name='No Site Row'), author='bob', name='No Site Row')
        for label, tokens in (('Float', 12.6), ('Negative', -5), ('Huge', 10 ** 12), ('Text', '123'), ('Flag', True)):
            special('chub', dict(base, name=f'Tokens {label}'), author='bob', name=f'Tokens {label}',
                    metadata={'totalTokens': tokens})
        special('chub', dict(base, name='Tokens Missing'), author='bob', name='Tokens Missing', metadata={'safety': {}})
        special('chub', dict(base, name='No Metadata'), author='bob', name='No Metadata', metadata=None)
        # Greetings as a list, a plain string, and missing
        special('chub', dict(base, name='Greeter', alternate_greetings=['First wyvern greeting.\nSecond line.',
                                                                         'Another "quoted" basilisk greeting.']),
                author='bob', name='Greeter')
        special('chub', dict(base, name='Greeter String', alternate_greetings='A single manticore greeting.'),
                author='bob', name='Greeter String')
        # Embedded data and junk that must not flood the word index
        special('chub', dict(base, name='Data Uri', description='Portrait: data:image/png;base64,'
                             + 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ' * 40 + '== then a chimera appears. '
                             + 'a' * 80), author='bob', name='Data Uri')
        # A very large card: only the beginning is word-indexed
        big = self.text(200) + ' kraken ' + ' '.join(self.words(60000)) + ' leviathan'
        special('chub', dict(base, name='Huge Card', description=big), author='bob', name='Huge Card')
        # Missing pieces
        special('chub', {'name': 'Bare'}, author=None, name='Bare', added=None)
        special('nyaime', {'description': 'A nameless phoenix card.'}, author='Mira')
        special('generic', dict(base, name='No Creator', creator=''), name='No Creator',
                tagline='A generic tagline about cockatrices.')
        special('char_tavern', dict(base, name='Tavern Keeper', description='Keeps a tavern for wandering minotaurs.'),
                author='Bob Ross', name='The Tavern Keeper')
        special('char_tavern', dict(base, name='In The Card', description='Named by the card alone.'),
                key='pathowner/in-the-card')
        special('char_tavern', {'description': 'Named by nothing but its path.'}, key='loose-path', name='  ')
        special('booru', dict(base, name='Booru Card', description='A booru pegasus.'), author='saberfan',
                name='Booru Card')
        # Three stored versions of the same card, the newest neither first nor last in the table
        versions = [('The newer hydra version.', 30, False), ('The older hydra version.', 0, True),
                    ('The middle hydra version.', 10, True)]
        for text, days, superseded in versions:
            special('chub', dict(base, name='Versioned', description=text), author='bob', name='Versioned',
                    key=900000001, added=self.start + timedelta(days=days), superseded=superseded,
                    site={'downloads': 42, 'tags': ['versioned']})
        # A row that cannot be read (NUL in a json column): the build must skip it and go on
        self.serial += 1
        broken = self.record('generic', dict(base, name='Broken', description='unreadable'), name='Broken')
        broken['raw_definition'] = '{"data": {"name": "Broken", "description": "nul \\u0000 inside"}}'
        broken['expect'] = None
        cards.append(broken)
        return cards

    def generate(self, count):
        """Every stored row: `count` ordinary cards (some in several versions) and the special ones."""
        cards = [row for _ in range(count) for row in self.card()]
        cards += self.specials()
        self.rnd.shuffle(cards)
        return cards


def expected_tags(card, *more):
    """What the index build makes of a card's tags and of the lists merged into them."""
    if isinstance(card, str):
        card = card.split(',')
    out = []
    for tags in (card,) + more:
        if not isinstance(tags, list):
            continue
        for tag in tags:
            if not isinstance(tag, str):
                continue
            tag = tag.replace('\r', ' ').replace('\n', ' ').replace('\t', ' ').strip(' ').lower()
            if tag and len(tag) <= 100 and tag not in out:
                out.append(tag)
    return out


def expected_count(value, high):
    """What the index build makes of a JSON counter: a whole number in 0..high, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(min(max(Decimal(str(value)).quantize(Decimal(1), rounding=ROUND_HALF_UP), 0), high))


def populate(conn, cards, seed=1):
    """Create the tables and insert the cards. The database must not have them yet."""
    rnd = random.Random(seed)
    cur = conn.cursor()
    cur.execute(DDL)

    def image(card):
        return hashlib.md5(str(card['id']).encode()).hexdigest()

    def definition(card):
        return card['raw_definition'] or json.dumps(card['definition'], ensure_ascii=False)

    def metadata(card):
        return None if card['metadata'] is None else json.dumps(card['metadata'])

    by_source = {}
    for card in cards:
        by_source.setdefault(card['source'], []).append(card)
    # Version numbers, oldest first, as the archive counts them.
    for rows in by_source.values():
        counted = {}
        for card in sorted(rows, key=lambda c: c['added'] or datetime.min.replace(tzinfo=timezone.utc)):
            counted[card['id']] = card['increment'] = counted.get(card['id'], 0) + 1

    def insert(table, columns, rows, template=None):
        execute_values(cur, f'INSERT INTO {table} ({columns}) VALUES %s', rows, template=template, page_size=500)

    def site_rows(source):
        """One row per card in the site's own table, plus the occasional stale duplicate."""
        counter, tags, flag = SITES[source][3:]
        rows, seen = [], set()
        for card in by_source.get(source, []):
            site = card['site']
            if site is None or card['id'] in seen:
                continue
            seen.add(card['id'])
            updated = card['added'] or datetime(2024, 1, 1, tzinfo=timezone.utc)
            for values, age in ((site, 0), (site.get('stale'), 10)):
                if values is None:
                    continue
                node = {'name': card['name'], 'views': rnd.randint(0, 9000)}
                if 'downloads' in values:
                    node[counter] = values['downloads']
                if values.get('tags') is not None:
                    node[tags] = values['tags']
                if flag and 'nsfw' in values:
                    node[flag] = values['nsfw']
                rows.append((card['author'], card['name'], card['id'], json.dumps(node, ensure_ascii=False),
                             updated - timedelta(days=age)))
        rnd.shuffle(rows)
        return rows

    chub = by_source.get('chub', [])
    insert('chub_character_def', 'author, name, id, full_path, definition, image_hash, added, source, metadata, increment',
           [(c['author'], c['name'], c['id'], f"{c['author']}/{c['id']}", definition(c), image(c), c['added'],
             'chub', metadata(c), c['increment']) for c in chub],
           '(%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s)')
    insert('chub_character', 'author, name, id, data, updated, chats, ratings, hidden', site_rows('chub'),
           "(%s, %s, %s, %s::jsonb, %s, '{}', '{}', false)")

    insert('generic_character_def', 'card_data_hash, name, definition, image_hash, tagline, added, metadata, source, hidden, increment',
           [(c['id'], c['name'], definition(c), image(c), c['tagline'], c['added'], metadata(c), 'catbox', False, 1)
            for c in by_source.get('generic', [])], '(%s, %s, %s::json, %s, %s, %s, %s::jsonb, %s, %s, %s)')
    insert('booru_character_def', 'author, name, id, definition, tags, image_hash, metadata, added, source, hidden',
           [(c['author'], c['name'], c['id'], definition(c), c['table_tags'], image(c), metadata(c), c['added'],
             'booru', False) for c in by_source.get('booru', [])],
           '(%s, %s, %s, %s::jsonb, %s::text[], %s, %s::jsonb, %s, %s, %s)')
    insert('webring_character_def', 'card_data_hash, name, author, definition, image_hash, tagline, added, metadata, hidden, increment',
           [(c['id'], c['name'], c['author'], definition(c), image(c), c['tagline'], c['added'], metadata(c), False, 1)
            for c in by_source.get('webring', [])], '(%s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s, %s)')

    tavern = by_source.get('char_tavern', [])
    insert('char_tavern_character_def', 'author, name, path, definition, image_hash, added, metadata, increment',
           [(c['author'], c['name'], c['id'], definition(c), image(c), c['added'], metadata(c), c['increment'])
            for c in tavern], '(%s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s)')
    insert('char_tavern_character', 'author, name, path, data, updated, reviews', site_rows('char_tavern'),
           "(%s, %s, %s, %s::jsonb, %s, '[]')")
    for source in ('risuai', 'nyaime'):
        insert(f'{source}_character_def', 'author, name, id, definition, image_hash, metadata, added, source, increment',
               [(c['author'], c['name'], c['id'], definition(c), image(c), metadata(c), c['added'], source,
                 c['increment']) for c in by_source.get(source, [])],
               '(%s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s)')
        insert(f'{source}_character', 'author, name, id, node, updated, hidden', site_rows(source),
               '(%s, %s, %s, %s::jsonb, %s, false)')
    insert('hidden', '"table", id', [('chub_character', '1'), ('generic_character_def', 'abc')])
    conn.commit()
    cur.close()


def main():
    from app import get_db_connection

    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--cards', type=int, default=5000, help='ordinary cards to generate (default: %(default)s)')
    parser.add_argument('--seed', type=int, default=1)
    args = parser.parse_args()

    conn = get_db_connection()
    cards = Generator(args.seed).generate(args.cards)
    populate(conn, cards, args.seed)
    conn.close()
    stored = sum(1 for card in cards if not card['superseded'])
    print(f'Created {len(cards):,} rows for {stored:,} cards. Now run: python build_search_index.py')


if __name__ == '__main__':
    main()
