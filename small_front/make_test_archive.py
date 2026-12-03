"""Create a synthetic character archive for development and tests.

Fills an EMPTY database with source tables shaped like the real archive's
(V1 and V2 cards, json and jsonb columns, missing fields, odd tags, CJK text,
one unreadable row, ...) so the index build and the search can be exercised
without the real data:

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
AUTHORS = ['anon', 'Anonymous', 'saberfan', 'Lore Master', 'night_owl', 'Mira', 'x_Dragon_x',
           'bob', 'Bob Ross', 'the-archivist', 'カード職人', 'elfwatcher']
SOURCE_SHARES = (('chub', 55), ('char_tavern', 12), ('risuai', 12), ('generic', 8),
                 ('booru', 5), ('webring', 4), ('nyaime', 4))

DDL = """
CREATE TABLE chub_character_def (id integer, author text, full_path text, name text, definition jsonb,
    raw bytea, image_hash text, metadata jsonb, added timestamptz);
CREATE TABLE chub_character (id integer PRIMARY KEY, author text, name text, data jsonb, ratings jsonb,
    chats jsonb, added timestamptz, updated timestamptz, hidden boolean);
CREATE TABLE generic_character_def (card_data_hash text, name text, definition json, raw bytea,
    image_hash text, metadata json, summary text, tagline text, source text, source_url text,
    added timestamptz, hidden boolean);
CREATE TABLE booru_character_def (id integer, author text, name text, definition jsonb, raw bytea,
    image_hash text, metadata jsonb, summary text, tagline text, comments jsonb, created timestamptz,
    added timestamptz, hidden boolean);
CREATE TABLE webring_character_def (card_data_hash text, author text, name text, definition jsonb,
    raw bytea, image_hash text, metadata jsonb, summary text, tagline text, added timestamptz, hidden boolean);
CREATE TABLE char_tavern_character_def (path text, definition jsonb, raw bytea, image_hash text,
    metadata jsonb, added timestamptz);
CREATE TABLE char_tavern_character (path text PRIMARY KEY, author text, name text, data jsonb,
    reviews jsonb, hidden boolean);
CREATE TABLE risuai_character_def (id text, author text, definition jsonb, raw bytea, image_hash text,
    metadata jsonb, added timestamptz);
CREATE TABLE risuai_character (id text PRIMARY KEY, author text, name text, node jsonb, hidden boolean);
CREATE TABLE nyaime_character_def (id integer, author text, definition jsonb, raw bytea, image_hash text,
    metadata jsonb, added timestamptz);
CREATE TABLE nyaime_character (id integer PRIMARY KEY, author text, name text, node jsonb,
    added timestamptz, updated timestamptz, hidden boolean);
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

    def card(self, source=None, size=None):
        """One ordinary card."""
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
        return self.record(source, data, author=rnd.choice(AUTHORS), name=name)

    def record(self, source, data, author=None, name=None, v1=False, tagline=None, added='auto',
               raw_definition=None, key=None):
        """Wrap card data into a row of the given source and work out what the index should hold."""
        rnd = self.rnd
        serial = self.serial
        if added == 'auto':
            added = self.start + timedelta(seconds=rnd.randint(0, 86400 * 900))
        definition = dict(data) if v1 else {'spec': 'chara_card_v2', 'spec_version': '2.0', 'data': data}
        row = {'source': source, 'definition': definition, 'raw_definition': raw_definition,
               'added': added, 'author': author, 'name': name, 'tagline': tagline}
        creator = (data.get('creator') or '').strip() or None
        if source in ('chub', 'booru', 'nyaime'):
            row['id'] = key if key is not None else serial
            expect_id = str(row['id'])
        elif source == 'risuai':
            row['id'] = key or hashlib.md5(f'risu{serial}'.encode()).hexdigest()[:16]
            expect_id = row['id']
        elif source == 'char_tavern':
            slug = (name or 'card').lower().replace(' ', '-')
            row['id'] = key or f"{(author or 'anon').lower().replace(' ', '_')}/{slug}-{serial}"
            expect_id = row['id']
        else:
            row['id'] = key or hashlib.sha256(f'{source}{serial}'.encode()).hexdigest()
            expect_id = row['id']

        card_name = data.get('name') if isinstance(data.get('name'), str) else None
        if source in ('chub', 'generic', 'booru', 'webring'):
            expect_name, expect_author = name, author
        elif source == 'char_tavern':
            expect_name, expect_author = row['id'], None
        else:
            expect_name, expect_author = (card_name or author), author
        if source in ('generic', 'char_tavern'):
            expect_author = creator or ''
        author_search = {'generic': creator, 'char_tavern': row['id']}.get(source, author)

        parts = [data.get(k) for k in CONTENT_KEYS]
        greetings = data.get('alternate_greetings')
        if isinstance(greetings, list):
            parts.append('\n'.join(str(g) for g in greetings) if greetings else None)
        else:
            parts.append(greetings)
        parts += [data.get(k) for k in LEGACY_KEYS]
        if source in ('generic', 'webring'):
            parts.append(tagline)
        row['expect'] = {
            'source': source, 'id': expect_id,
            'name': (expect_name or '').strip() if expect_name is not None else None,
            'author': expect_author,
            'author_search': author_search.strip() if author_search else None,
            'tags': expected_tags(data.get('tags')),
            'content': '\n'.join(p for p in parts if p is not None).lower(),
            'added': added,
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
                author='Bob Ross', name='Tavern Keeper')
        special('booru', dict(base, name='Booru Card', description='A booru pegasus.'), author='saberfan',
                name='Booru Card')
        # Two stored versions of the same card
        first = special('chub', dict(base, name='Versioned', description='The older hydra version.'),
                        author='bob', name='Versioned', key=900000001, added=self.start)
        special('chub', dict(base, name='Versioned', description='The newer hydra version.'),
                author='bob', name='Versioned', key=first['id'], added=self.start + timedelta(days=30))
        # A row that cannot be read (NUL in a json column): the build must skip it and go on
        self.serial += 1
        broken = self.record('generic', dict(base, name='Broken', description='unreadable'), name='Broken')
        broken['raw_definition'] = '{"data": {"name": "Broken", "description": "nul \\u0000 inside"}}'
        broken['expect'] = None
        cards.append(broken)
        return cards

    def generate(self, count):
        cards = [self.card() for _ in range(count)]
        cards += self.specials()
        self.rnd.shuffle(cards)
        return cards


def expected_tags(tags):
    """What the index build makes of a card's tags."""
    if isinstance(tags, str):
        tags = tags.split(',')
    if not isinstance(tags, list):
        return []
    out = []
    for tag in tags:
        if not isinstance(tag, str):
            continue
        tag = tag.replace('\r', ' ').replace('\n', ' ').replace('\t', ' ').strip(' ').lower()
        if tag and len(tag) <= 100 and tag not in out:
            out.append(tag)
    return out


def populate(conn, cards, seed=1):
    """Create the source tables and insert the cards. The database must not have them yet."""
    rnd = random.Random(seed)
    cur = conn.cursor()
    cur.execute(DDL)

    def image(card):
        return hashlib.md5(str(card['id']).encode()).hexdigest()

    def definition(card):
        return card['raw_definition'] or json.dumps(card['definition'], ensure_ascii=False)

    def metadata(card):
        tokens = len(card['expect']['content']) // 4 if card['expect'] else 0
        return json.dumps({'totalTokens': tokens, 'safety': {'nsfw': 'nsfw' in (card['expect'] or {}).get('tags', [])}})

    by_source = {}
    for card in cards:
        by_source.setdefault(card['source'], []).append(card)

    def insert(table, columns, rows, template=None):
        execute_values(cur, f'INSERT INTO {table} ({columns}) VALUES %s', rows, template=template, page_size=500)

    insert('chub_character_def', 'id, author, full_path, name, definition, image_hash, metadata, added',
           [(c['id'], c['author'], f"{c['author']}/{c['id']}", c['name'], definition(c), image(c), metadata(c), c['added'])
            for c in by_source.get('chub', [])], '(%s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s)')
    seen = set()
    site_rows = []
    for c in by_source.get('chub', []):
        if c['id'] in seen:
            continue
        seen.add(c['id'])
        stars = int(rnd.paretovariate(1.2))
        site_rows.append((c['id'], c['author'], c['name'], json.dumps({
            'id': c['id'], 'name': c['name'], 'starCount': stars, 'nChats': stars * 3, 'n_favorites': stars // 4,
            'rating': round(rnd.uniform(1, 5), 2), 'ratingCount': stars // 10, 'nTokens': rnd.randint(200, 6000),
            'topics': (c['expect'] or {}).get('tags', []), 'nsfw_image': rnd.random() < 0.2,
        }), '[]', '[]', c['added'], c['added'], rnd.random() < 0.01))
    insert('chub_character', 'id, author, name, data, ratings, chats, added, updated, hidden', site_rows,
           '(%s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s)')

    insert('generic_character_def', 'card_data_hash, name, definition, image_hash, metadata, tagline, source, added, hidden',
           [(c['id'], c['name'], definition(c), image(c), metadata(c), c['tagline'], 'catbox', c['added'], False)
            for c in by_source.get('generic', [])], '(%s, %s, %s::json, %s, %s::json, %s, %s, %s, %s)')
    insert('booru_character_def', 'id, author, name, definition, image_hash, metadata, added, hidden',
           [(c['id'], c['author'], c['name'], definition(c), image(c), metadata(c), c['added'], False)
            for c in by_source.get('booru', [])], '(%s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s)')
    insert('webring_character_def', 'card_data_hash, author, name, definition, image_hash, metadata, tagline, added, hidden',
           [(c['id'], c['author'], c['name'], definition(c), image(c), metadata(c), c['tagline'], c['added'], False)
            for c in by_source.get('webring', [])], '(%s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s)')
    insert('char_tavern_character_def', 'path, definition, image_hash, metadata, added',
           [(c['id'], definition(c), image(c), metadata(c), c['added']) for c in by_source.get('char_tavern', [])],
           '(%s, %s::jsonb, %s, %s::jsonb, %s)')
    insert('char_tavern_character', 'path, author, name, data, reviews, hidden',
           [(c['id'], c['author'], c['name'], json.dumps({'views': rnd.randint(0, 9000), 'likes': rnd.randint(0, 500)}),
             '[]', False) for c in by_source.get('char_tavern', [])], '(%s, %s, %s, %s::jsonb, %s::jsonb, %s)')
    insert('risuai_character_def', 'id, author, definition, image_hash, metadata, added',
           [(c['id'], c['author'], definition(c), image(c), metadata(c), c['added']) for c in by_source.get('risuai', [])],
           '(%s, %s, %s::jsonb, %s, %s::jsonb, %s)')
    insert('risuai_character', 'id, author, name, node, hidden',
           [(c['id'], c['author'], c['name'], json.dumps({'download': rnd.randint(0, 5000)}), False)
            for c in by_source.get('risuai', [])], '(%s, %s, %s, %s::jsonb, %s)')
    insert('nyaime_character_def', 'id, author, definition, image_hash, metadata, added',
           [(c['id'], c['author'], definition(c), image(c), metadata(c), c['added']) for c in by_source.get('nyaime', [])],
           '(%s, %s, %s::jsonb, %s, %s::jsonb, %s)')
    insert('nyaime_character', 'id, author, name, node, added, updated, hidden',
           [(c['id'], c['author'], c['name'], json.dumps({'likes': rnd.randint(0, 300)}), c['added'], c['added'], False)
            for c in by_source.get('nyaime', [])], '(%s, %s, %s, %s::jsonb, %s, %s, %s)')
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
    print(f'Created {len(cards):,} cards. Now run: python build_search_index.py')


if __name__ == '__main__':
    main()
