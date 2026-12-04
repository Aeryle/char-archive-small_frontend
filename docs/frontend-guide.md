# Character Archive Frontend Guide

This document describes the frontend web application for searching and downloading character cards from the Character Archive.

## Overview

The frontend is a Flask-based web application with a Tailwind CSS UI that provides:
- Search across all character sources by name, author, tags and card content,
  with a filter sidebar, boolean operators, wildcards and an optional regex mode
- Browsing, sorting and shareable search URLs
- Character card previews with images
- Detailed character information dialog
- Character card downloads (PNG with embedded data, or JSON)

## Architecture

```
small_front/
├── app.py                 # Flask API backend
├── search_query.py        # Query language: parser and serializer
├── search_sql.py          # Search index layout and SQL generation
├── build_search_index.py  # Builds the search index table (run once); --dry-run, --inspect
├── make_test_archive.py   # Synthetic archive for development and tests
├── test_search_*.py       # Tests (python -m unittest)
├── templates/
│   └── index.html         # Page markup
├── static/
│   ├── css/app.css        # Styles on top of Tailwind
│   └── js/                # ES modules, no build step
├── requirements.txt       # Python dependencies
└── Dockerfile             # Container configuration
```

### Backend (app.py)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | Serves the main HTML page |
| `/card/<source>/<id>` | GET | The same page with that card open: the card's address |
| `/api/search` | GET | Search or browse characters |
| `/api/suggest` | GET | Autocomplete for tags and authors |
| `/api/parse` | GET | Check a query without running it |
| `/api/character/<source>/<id>` | GET | Get detailed character info |
| `/api/card/<source>/<id>` | GET | Download character card (PNG) |
| `/api/card/<source>/<id>/json` | GET | Download character definition (JSON) |
| `/image/<hash>` | GET | Serve character image by hash |
| `/api/stats` | GET | Card counts per source and index information |

#### Search API Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `q` | string | empty | Search query (see the Searching section of the README); empty = browse |
| `mode` | string | advanced | `simple`: `q` is plain words, `"phrases"`, `-exclusions`, `*` |
| `regex` | flag | off | `1` to treat every term of `q` as a regular expression |
| `fields` | string | `name,author,tags` | Fields that terms without a `field:` prefix are matched against (`name`, `author`, `tags`, `content`) |
| `source` | string | `all` | Comma-separated sources (chub, generic, booru, webring, char_tavern, risuai, nyaime) |
| `tag`, `xtag` | repeatable | - | Tags a card must / must not have |
| `tag_mode` | string | all | `any`: one of the `tag` values is enough |
| `author` | repeatable | - | Exact author (any of them) |
| `text` | string | - | Words that must be in the card text (simple syntax) |
| `sort` | string | `best` | `best`, `new`, `old`, `name`, `popular` (most downloaded first; when the index has download counts) |
| `tokens_min`, `tokens_max` | int | - | Range of the card's token count |
| `nsfw` | string | - | `hide` or `only`; not available yet (the index does not fill `nsfw`) |
| `page` | int | 1 | Page number |
| `per_page` | int | 24 | Results per page (maximum 100) |

`tag`, `xtag`, `author` and `text` are always literal, also when `regex=1`.

Errors are returned as `{"error": "..."}`: HTTP 400 for a query that cannot be parsed (`position` is the
offending character), an invalid regular expression, or a search too broad to check (`"reason": "too_broad"`);
HTTP 503 when the search index is missing or outdated (`"index": "missing" | "outdated"`); HTTP 504 when a
search exceeds `SEARCH_TIMEOUT_MS` (default 60000).

#### The search index

`build_search_index.py` creates `card_search_index`, one row per card. A card stored in several versions is
indexed in its newest one only (`ORDER BY added DESC`, as the details and download endpoints pick it);
`--all-versions` indexes every stored row instead.

| Column | Content |
|--------|---------|
| `k` | bigint key; `ORDER BY k DESC` is newest first (seconds of `added` in the high bits, a sequence number below) |
| `source`, `id`, `name`, `author`, `image_hash`, `added`, `tagline` | What the result list shows |
| `author_search` | Text that `author:` terms match |
| `tags_arr` | `text[]` of lower-cased, trimmed, de-duplicated tags: the card's own first, then those the source site lists for it |
| `content` | Lower-cased card text (description, personality, scenario, greetings, examples, notes, prompts) |
| `lexemes` | `tsvector`: every word of `content`, every CJK / Hangul / Thai character on its own, and the filter entries `t=<tag>`, `s=<source>`, `a=<author>` |
| `tokens` | `metadata.totalTokens` of the card's row |
| `popularity` | The source site's download counter for the card (`chub_character.data.starCount`, `char_tavern_character.data.downloads`, `risuai_character.node.download`, `nyaime_character.node.downloads`); NULL for the other sources |
| `nsfw` | Reserved; NULL until it is derived from `metadata.safety` |

Indexes: unique btree on `k`; btree on `(id, source)`; GIN on `lexemes` and on `tags_arr`; `pg_trgm` GIN on
`name`, `author_search` and (unless `--no-substring-index`) `content`; btrees for exact authors and the name /
popularity orders.

The build does not rely on indexes of the archive's own tables. It first copies what the sites' tables say about
each card (counter, tags) into temporary tables, picks the rows to index by their position (`ctid`), and then
loads them 1,000 at a time; a row that cannot be read is narrowed down, skipped and reported.
`card_search_tags` and `card_search_authors` hold the tag and author vocabularies with counts.

Two functions are created with the index:

- `card_search_norm(text)` defines what a word is, for indexing and for querying: it lower-cases, turns
  punctuation and symbols into spaces, drops `data:` URIs and 50+ character runs, and separates the characters
  of scripts written without spaces. The text-search parser then only sees plain words (`simple` configuration:
  no stemming, no stop words).
- `card_search_words(tsquery[], bits[], ...)` answers lexeme queries. Its own settings force the GIN index and
  keep the bitmap exact. Left to itself the planner prefers a sequential scan for common words, which would read
  every card's lexemes.

Card text, lexemes and the tagline are stored out of line, so a row of the table itself is a few hundred bytes.
The table comment holds a JSON description (layout version, build date, counts, which optional parts exist);
an index built for another layout version is rejected until rebuilt.

#### How a search is executed

The rule: card text and lexemes are never used as a filter on rows. `search_query.py` parses the query into a
tree; `search_sql.py` compiles it:

1. Default fields are resolved (a field-less term becomes an OR over the selected fields), negations are pushed
   down to the terms, and PostgreSQL classifies each content term (no word / one word / several) with
   `card_search_norm` in one cheap round trip.
2. The tree is cut into **leaves**, each answered by one index:
   - conditions on name / author / tags: one ordinary scan with a boolean WHERE over inline columns;
   - content words and prefixes, with the tag / exact-author conditions beside them and the source filter:
     merged into one tsquery and answered through `card_search_words()`.
3. Every leaf emits `(k, bit)`. One `GROUP BY k` ORs the bits and the tree is evaluated over that mask.
   A query that is a single leaf skips this step.
4. Conditions that need the text itself are **checks**: a phrase or punctuated term (its words are a leaf, the
   exact text is the check), a CJK term, a substring or regex. They run in a second stage, only for the cards
   the mask could not decide, reading the text once per card. If more than `SEARCH_QUICK_VERIFY` (2,000) cards
   are left and a substring / regex term has a distinctive literal, that term is answered from the trigram
   index on `content` instead. If more than `SEARCH_VERIFY_LIMIT` cards would have to be read, the search is
   refused.
5. `hits` holds only keys; the display columns are joined for the page shown. Best match ranks cards whose name
   equals the whole query first, then cards whose name matches every term, then the rest, newest first.

An empty query (browsing) reads the key index directly.

### Frontend (templates/index.html, static/)

Single-page application using:
- **Tailwind CSS** (via CDN) and `static/css/app.css`
- **Vanilla JavaScript** ES modules, no build step
- Dark theme with purple accents

| Module | Purpose |
|--------|---------|
| `main.js` | Wiring; runs searches |
| `state.js` | The search state, mirrored in the address bar; preferences in `localStorage` |
| `api.js` | Calls to the JSON API |
| `sidebar.js`, `suggest.js` | Filter sidebar and its autocomplete |
| `advanced.js` | Search box, advanced query editor, syntax help, filters as query text |
| `results.js` | Result count, active filters, card grid, pagination |
| `modal.js` | Card details dialog |
| `util.js` | Helpers, including `cleanCardText()` for the short previews |

Features:
- Filter sidebar (sources, tag include / exclude with autocomplete, authors, card text, "search in"); a drawer on phones
- Simple search box and an advanced query editor with insert buttons, regex switch and cheat sheet
- Active filters as removable chips; the filters shown as query text ("Edit as query")
- Sorting, numbered pagination, results per page
- Card grid with lazy-loaded images, clickable tags and authors
- Card details with every text section, previous / next, an address per card (`/card/<source>/<id>`; the older `#/card/...` links still work)
- Every search is a URL: bookmarks, sharing and the back button work

## Database Schema

The frontend reads these tables:

| Source | Table | Name | Author |
|--------|-------|------|--------|
| chub | chub_character_def | `name` | `author` |
| generic | generic_character_def | `name` | the card's `creator` |
| booru | booru_character_def | `name` | `author` |
| webring | webring_character_def | `name` | `author` |
| char_tavern | char_tavern_character_def | `path` | `path` (search) / the card's `creator` (shown) |
| risuai | risuai_character_def | card name (`definition`) | `author` |
| nyaime | nyaime_character_def | card name (`definition`) | `author` |

Tags and content come from the `definition` column of every table and are copied into
`card_search_index` by `build_search_index.py`.

### Character Definition Structure

The `definition` JSONB column contains character data:

```json
{
  "data": {
    "name": "Character Name",
    "description": "Character description/persona",
    "first_mes": "First message/greeting",
    "tags": ["tag1", "tag2"],
    "creator": "username",
    "scenario": "...",
    "personality": "...",
    "mes_example": "Example messages..."
  },
  "spec": "chara_card_v2",
  "spec_version": "2.0"
}
```

## Image Storage

Images are stored in `archive/hashed-data/` using MD5 hash sharding:
- Path: `/{h[0]}/{h[1]}/{h[2]}/{h[3:]}`
- Example: `54db4830ceab552d4824dd5b016f4b06` → `/5/4/d/b4830ceab552d4824dd5b016f4b06`

## Docker Configuration

The frontend runs as a Docker container:

```yaml
frontend:
  build:
    context: ./small_front
    dockerfile: Dockerfile
  environment:
    DB_HOST: postgres
    DB_PORT: "5432"
    DB_NAME: char_archive
    DB_USER: char_archive
    DB_PASSWORD: "${POSTGRES_PASSWORD:?set it in .env, see .env.example}"
    ARCHIVE_PATH: /archive
  volumes:
    - "${ARCHIVE_PATH:-./archive}:/archive:ro"
  ports:
    - "${FRONTEND_BIND:-0.0.0.0}:${FRONTEND_PORT:-8080}:5000"
```

The password, the archive's folder, the address and the port come from `.env` (see `.env.example`). HTTPS
is added by a reverse proxy on the server, outside this project (README, "HTTPS").

## Development

### Rebuild after changes
```bash
docker compose build frontend && docker compose up -d frontend
```

### View logs
```bash
docker compose logs -f frontend
```

### Tests
```bash
cd small_front
python -m unittest                      # no database needed
SEARCH_TEST_DB=1 DB_HOST=... python -m unittest test_search_db   # against a throwaway PostgreSQL, see the README
```

### Test API directly
```bash
curl "http://localhost:8080/api/search?q=test&page=1"
curl "http://localhost:8080/api/stats"
```

## Troubleshooting

### "The search index has not been built" / "has to be rebuilt"
- Build the search index: `docker compose exec frontend python build_search_index.py`
- Rebuild it after the database changes or after an update that changes the index layout

### A search is refused as too broad, or times out
- A phrase, substring or regex on card text is checked against the cards themselves; add a tag, a source or a
  rarer word, or raise `SEARCH_VERIFY_LIMIT` / `SEARCH_TIMEOUT_MS`

### Search returns no results
- Content matches whole words (`elf*` for "elves")
- Check database connection in logs
- Test database directly with psql

### Images not loading
- Verify archive mount is correct
- Check image hash exists in hashed-data
- Check file permissions on archive folder

### Container keeps restarting
- Check logs: `docker compose logs frontend`
- Verify database is healthy before frontend starts
