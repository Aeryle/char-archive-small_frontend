# Character Archive Frontend

A Flask-based web application for searching and downloading character cards from the Character Archive. Features a filter-first Tailwind CSS interface, a boolean query language, fast full-text search over card content, character previews, and card downloads.

![Python](https://img.shields.io/badge/python-3.11-blue.svg)
![Flask](https://img.shields.io/badge/flask-3.0-green.svg)

## Features

- **Search** across all character sources (Chub, Character Tavern, RisuAI, Nyaime, Booru, Webring, Generic) by name, author, tags and card content
- **Filter sidebar**: sources, tags to require or exclude (with autocomplete and counts), exact authors, words in the card text
- **Simple and advanced search**: plain words by default; an Advanced switch turns the box into a query editor with `AND` / `OR` / `NOT`, parentheses, fields, wildcards and an optional **regex mode**
- **Fast content search**: words in card text are answered from a word index without reading the cards
- **Sorting**: best match (name matches first), newest, oldest, name, most downloaded
- **Token counts and download counts** from the archive's metadata: filter by card size, see and sort by downloads
- **Browsing**: with no query the newest cards are listed; every search is a shareable URL
- **Card details** with every text section, clickable tags and author, previous / next
- **Card downloads** in PNG format with embedded character data, or as JSON
- **Responsive design** with dark theme and purple accents; the sidebar becomes a drawer on phones

## Architecture

### Backend (`small_front/`)

| File | Purpose |
|------|---------|
| `app.py` | Flask API |
| `search_query.py` | Query language: parser and serializer |
| `search_sql.py` | Search index layout and SQL generation |
| `build_search_index.py` | Builds the search index (`--dry-run` rehearses it, `--inspect` describes the database) |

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

### Frontend (`small_front/templates/index.html`, `small_front/static/`)

Single-page application using:
- **Tailwind CSS** (via CDN) plus `static/css/app.css`
- **Vanilla JavaScript** ES modules in `static/js/` (no build step)

## Prerequisites

- Docker Engine (20.10+)
- Docker Compose (v2.0+)
- PostgreSQL 14 or newer with Character Archive data (the compose file runs 16)
- The image archive: a folder that contains `hashed-data/`. It is expected at `./archive` next to
  `docker-compose.yml`; `ARCHIVE_PATH` in `.env` points elsewhere

## Quick Start

### 1. Set Up Environment Variables

Passwords, addresses, ports and the archive's folder are not written into `docker-compose.yml`; they come from
a `.env` file next to it, which stays on the server and is not committed. Copy the example and fill it in:

```bash
cp .env.example .env
```

| Variable | Default | Meaning |
|----------|---------|---------|
| `POSTGRES_PASSWORD` | required | Password of the database user `char_archive` |
| `PGADMIN_DEFAULT_EMAIL`, `PGADMIN_DEFAULT_PASSWORD` | required | Login of pgAdmin |
| `ARCHIVE_PATH` | `./archive` | Folder on the server that contains `hashed-data/` (the card images); absolute, or relative to `docker-compose.yml` |
| `FRONTEND_BIND`, `FRONTEND_PORT` | `0.0.0.0`, `8080` | Where the site is served over plain HTTP |
| `SITE_ADDRESS` | `localhost` | What people type for HTTPS: the server's IP address or a domain name. The certificate is made out to it |
| `HTTPS_BIND`, `HTTPS_PORT` | `0.0.0.0`, `8081` | Where the site is served over HTTPS, see [HTTPS](#5-https) |
| `POSTGRES_BIND`, `POSTGRES_PORT` | `127.0.0.1`, `5432` | Where PostgreSQL is reachable from outside Docker |
| `PGADMIN_BIND`, `PGADMIN_PORT` | `127.0.0.1`, `5050` | Where pgAdmin is reachable |

PostgreSQL and pgAdmin read their passwords only on their very first start. On a server that is already set
up, write the passwords it was set up with; a new value in `.env` does not change the password of an existing
database (that takes `ALTER USER char_archive PASSWORD '...'` in `psql`, then the same value in `.env`).

A `*_BIND` value is the address of the server a port is opened on: `0.0.0.0` for every address (reachable from
outside), `127.0.0.1` for the server itself only, or one of the server's own addresses. Docker opens these ports
past `ufw`, so keep the database and pgAdmin off public addresses. After changing `.env`, run `docker compose up -d`.

The frontend container itself is configured with these variables (set in `docker-compose.yml`):

```bash
DB_HOST=postgres              # PostgreSQL host
DB_PORT=5432                  # PostgreSQL port
DB_NAME=char_archive          # Database name
DB_USER=char_archive          # Database user
DB_PASSWORD=your_password     # Database password
ARCHIVE_PATH=/archive         # Where the archive folder appears inside the container
SEARCH_TIMEOUT_MS=60000       # Optional: longest a search query may run (default 60s)
SEARCH_VERIFY_LIMIT=100000    # Optional: most cards one search may read in full (see Search Index)
SEARCH_WORK_MEM=32MB          # Optional: memory per sort / hash step of a search
```

### 2. Run with Docker Compose

Add this service to your `docker-compose.yml`:

```yaml
services:
  frontend:
    build:
      context: ./small_front
      dockerfile: Dockerfile
    environment:
      DB_HOST: postgres
      DB_PORT: "5432"
      DB_NAME: char_archive
      DB_USER: char_archive
      DB_PASSWORD: your_password_here
      ARCHIVE_PATH: /archive
    volumes:
      - ./archive:/archive:ro
    ports:
      - "8080:5000"
    depends_on:
      - postgres
    networks:
      - char_archive_network
```

Start the services:

```bash
docker compose up -d frontend
```

### 3. Build the Search Index

Required once (and again when the database changes), see [Search Index](#search-index):

```bash
docker compose exec frontend python build_search_index.py
```

### 4. Access the Frontend

Open your browser and navigate to:
- On the server itself: `http://localhost:8080`
- From elsewhere: `http://<server address>:8080`
- HTTPS: `https://<SITE_ADDRESS>:8081`, see [HTTPS](#5-https)

### 5. HTTPS

The `caddy` service in `docker-compose.yml` serves the frontend over HTTPS (`caddy/Caddyfile`). Tell it in `.env`
which address people type in the browser, the server's IP address or a domain name, and start it:

```bash
echo 'SITE_ADDRESS=203.0.113.7' >> .env    # your server's address
docker compose up -d --no-deps caddy       # then open https://203.0.113.7:8081
```

`HTTPS_PORT` changes the port and `HTTPS_BIND` the address of the server it is opened on, see
[step 1](#1-set-up-environment-variables). Plain HTTP stays available on `FRONTEND_PORT`; set
`FRONTEND_BIND=127.0.0.1` to keep it to the server itself.

The site answers on that port whatever address is typed; `SITE_ADDRESS` decides whom the certificate is made
out to. If it is not the address in the browser, the certificate warning says "wrong name" and cannot be made to
go away by installing the root certificate.

**With an IP address** Caddy signs the certificate itself and **browsers warn about it**. Either accept the
warning once in each browser, or install Caddy's root certificate on the devices that use the site:

```bash
docker compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt > caddy-root.crt
```

- Windows: `certutil -addstore -f Root caddy-root.crt` in an administrator prompt (Chrome and Edge use that store)
- macOS: add it in Keychain Access and set it to "Always Trust"
- Debian / Ubuntu: copy it to `/usr/local/share/ca-certificates/` and run `sudo update-ca-certificates`
- Firefox: Settings, Privacy & Security, Certificates, View Certificates, Authorities, Import

A device that trusts this root trusts every certificate signed with it, and the key that signs lies in
`db_data/caddy/` on the server: keep that folder private. It also holds the certificates, so the root
certificate stays the same across restarts.

**With a domain name** every browser trusts the certificate and nothing has to be installed: Caddy gets it from
Let's Encrypt and renews it by itself. Point the domain's DNS `A` record at the server's public IP address and set

```bash
SITE_ADDRESS=archive.example.org
HTTPS_PORT=443
```

Port 443 must then reach the server from the internet. To also redirect `http://` to `https://`, add `- "80:80"`
to the `caddy` service's ports.

The page's copy buttons (query, card link) need HTTPS or localhost: browsers offer the clipboard nowhere else.

## Searching

### The page

- **Search box**: type words; every word must match. `"quoted phrases"`, `-exclusions` and `*` wildcards work,
  nothing else is special, so a plain search can never be a syntax error.
- **Search in** (sidebar): where those words are looked for. Name, Author and Tags by default; Content is opt-in.
  The selection is remembered in the browser.
- **Filters** (sidebar): Sources, Tags (click to require, `−` to exclude, match *all* or *any*), Author (exact),
  Card text (words that must be in the card). Filters are combined with the search box using AND.
  Clicking a tag or an author on a card or in its details adds the filter.
- **Advanced**: the box becomes a query editor (syntax below) with insert buttons, a regex switch and a cheat sheet.
  The active filters are shown as query text, which can be copied or moved into the query with *Edit as query*.
- Everything is kept in the address bar: searches can be bookmarked and shared, and Back works.

### Query syntax (Advanced)

| Query | Matches |
|-------|---------|
| `elf fairy` | Both terms (`AND` is implicit) |
| `elf OR fairy` | Either term |
| `(elf OR fairy) AND (fantasy OR magic)` | Grouped conditions |
| `-elf`, `NOT elf` | Excludes a term or a group |
| `"dark elf"` | A phrase, matched literally |
| `tag:fantasy`, `name:saber`, `author:anon`, `content:dragon` | One field only |
| `tag:(elf OR fairy)` | A field applied to a whole group |
| `name:=saber`, `author:="Some Name"` | The whole name / author, not a part of it |
| `sab*`, `s?ber` | Wildcards: `*` any text, `?` one character |
| `tag:*` | Has any tag (`-tag:*` = untagged) |

- Operators are case-insensitive (`or` works); `&` and `|` are also accepted. `AND` binds tighter than `OR`.
- A term without a `field:` prefix is matched against the fields selected under **Search in**.
- **Names and authors** match partial text. **Tags** match the whole tag, ignoring case and surrounding spaces.
  A wildcard pattern must match the whole name, author or tag (`sab*` = starts with "sab").
- **Content** is the card text: description, personality, scenario, greetings, example messages, creator notes and prompts.
  It matches **whole words**:
  - `content:elf` finds the word "elf", not "herself" or "elves";
  - `content:elf*` finds words starting with "elf";
  - `content:"long ears"` finds that exact text, and its words must be whole words;
  - other wildcard shapes (`content:*elf*`, `content:e?f`) match the letters anywhere in the text;
  - Chinese, Japanese, Korean and Thai text has no word spacing and is matched anywhere.
- Quote a term or escape the character (`who\?`) to search for a literal `*` or `?`.
- The **`.*`** button turns on regex mode: every term is a case-insensitive PostgreSQL regular expression
  (`tag:^fem`, `name:"^(saber|rin)$"`). Quote patterns that contain spaces or parentheses. Sidebar filters stay literal.

### How fast is it?

Searches on names, authors, tags and **whole words in card text** are answered from indexes and never read the
cards themselves, however common the word is. Three kinds of search have to read card text:

- a quoted phrase or a term with punctuation (`"long ears"`, `half-elf`): only the cards containing all of its words are read;
- a substring or regex on content (`content:*elf*`): the substring index finds candidates for patterns with a
  distinctive literal; short patterns scan;
- CJK terms of more than one character: only the cards containing all of the characters are read.

Combine these with a tag, a source or another word and only the cards that pass the other conditions are read.
If a single search would have to read more than `SEARCH_VERIFY_LIMIT` cards in full (for example a phrase made
only of very common words with no other filter), it is refused with a hint instead of running into the timeout.

## Search Index

Searching needs a search index: the table `card_search_index` with one row per card (name, author, tags, text,
and a word index over the text), plus two small tables for autocomplete. Build it once after the database is
restored, and again whenever cards are added or changed, or after an update that changes the index layout:

```bash
docker compose exec frontend python build_search_index.py
```

- **Only the newest stored version of each card is indexed**: the version the details view and the downloads
  use. The archive keeps older versions of many cards (about a third of the stored rows are such older
  versions). `--all-versions` indexes those too, but a search then lists a card once per version while its
  details always show the newest.
- Building reads every indexed card once and prints its progress; on a full archive expect it to take a while.
  Indexing the card text for substring search is the slowest step. `--no-substring-index` skips it (substring and
  regex searches on card text then scan), `--work-mem 1GB` gives the index builds more memory.
- A step that runs longer than 30 seconds reports what it is doing every 30 seconds
  (`still working (2m30s): building index, 41%`), so a quiet stretch is not a hang.
- Over SSH, start a long build so that a lost connection cannot interrupt it, and follow its log:
  ```bash
  nohup docker compose run --rm -T --no-deps frontend python build_search_index.py > ~/index-build.log 2>&1 &
  tail -f ~/index-build.log        # Ctrl+C stops following, not the build
  ```
- Disk: roughly twice the cards' combined text, plus the substring index. The new index is built beside the old
  one and swapped in at the end, so both exist until the swap; searches keep working against the old one meanwhile.
- A card that cannot be read is skipped and listed at the end instead of aborting the build.
- **Without a current index the search does not work**: the API answers HTTP 503 and the page shows the build
  command. There is no slow fallback.
- `python build_search_index.py --dry-run` rehearses the build on a few hundred cards per source without
  storing anything: how many cards there are, what their index rows would look like, and an estimate of the
  loading time on this machine. `--inspect` prints a description of the database (tables, columns, a sample of
  the JSON metadata keys). Both run in a read-only session; nothing is changed.

### Updating an existing installation

The index layout changed in this version, so it has to be rebuilt once. To keep the old version searching while
the new index is built:

```bash
git pull
docker compose build frontend                                           # the running container is not touched
docker compose run --rm --no-deps frontend python build_search_index.py --dry-run   # optional: rehearse first
docker compose run --rm --no-deps frontend python build_search_index.py # builds, then swaps the index in
docker compose up -d frontend                                           # switch to the new version
```

Between the swap and the last command the old version reports the index as missing; run the last command right away.

### Optional PostgreSQL tuning

The compose file runs PostgreSQL with its stock memory settings. Searches work as they are, but more
`shared_buffers` keeps the index table and the hot index pages in PostgreSQL's own cache:

```yaml
  postgres:
    command: postgres -c shared_buffers=1GB
    shm_size: 1gb
```

## API Usage

### Search Characters

```bash
curl "http://localhost:8080/api/search?q=test&source=chub&page=1&per_page=24"
curl -G "http://localhost:8080/api/search" --data-urlencode 'q=(elf OR fairy) AND tag:fantasy' -d fields=name,tags
curl -G "http://localhost:8080/api/search" -d mode=simple -d q=saber -d tag=fantasy -d xtag=nsfw -d text=dragon
```

**Parameters:**
- `q`: Search query (see [Query syntax](#query-syntax-advanced)); empty = browse
- `mode` (optional): `simple` reads `q` as plain words (what the page's search box does by default)
- `regex` (optional): `1` to treat every term of `q` as a regular expression
- `fields` (optional): Comma-separated fields that terms without a `field:` prefix are matched against:
  `name`, `author`, `tags`, `content` (default: `name,author,tags`)
- `source` (optional): Comma-separated sources (chub, generic, booru, webring, char_tavern, risuai, nyaime) or `all`
- `tag`, `xtag` (optional, repeatable): Tags a card must / must not have; `tag_mode=any` for any of the `tag` values
- `author` (optional, repeatable): Exact author (any of them)
- `text` (optional): Words that must be in the card text (plain words, phrases, `-exclusions`)
- `sort` (optional): `best` (default: name matches first, then newest), `new`, `old`, `name`,
  `popular` (most downloaded on the source site first; cards without a counter last)
- `tokens_min`, `tokens_max` (optional): Range of the card's token count
- `page` (optional): Page number (default: 1)
- `per_page` (optional): Results per page (default: 24, maximum: 100)

Errors come back as `{"error": "..."}`: HTTP 400 for a query that cannot be parsed (with `position`), an invalid
regular expression, or a search that is too broad to check (`"reason": "too_broad"`); HTTP 503 when the search
index is missing or outdated; HTTP 504 when a search exceeds `SEARCH_TIMEOUT_MS`.

**Response:**
```json
{
  "results": [
    {
      "id": "123456",
      "source": "chub",
      "name": "Character Name",
      "author": "username",
      "image_hash": "abc123...",
      "added": "2024-12-01T00:00:00+00:00",
      "tagline": "First 150 characters of the description",
      "tags": ["fantasy", "elf"],
      "tokens": 1234,
      "popularity": 567,
      "nsfw": null
    }
  ],
  "total": 1000,
  "page": 1,
  "per_page": 24,
  "pages": 42,
  "took_ms": 18,
  "sort": "best",
  "query": "test tag:fantasy",
  "filters_query": "tag:fantasy"
}
```

`query` is the whole search as query text, `filters_query` the `tag` / `xtag` / `author` / `text` filters alone.
`tokens` is the card's token count and `popularity` its download counter on the source site when it was
archived; either is `null` when unknown. `nsfw` is not filled in yet.

### Autocomplete

```bash
curl "http://localhost:8080/api/suggest?field=tag&q=fan"
curl "http://localhost:8080/api/suggest?field=author&q=an"
```

Returns `[{"value": "fantasy", "count": 1234}, ...]`, most used first; an empty `q` lists the most used values.

### Get Character Details

```bash
curl "http://localhost:8080/api/character/chub/123456"
```

Returns the card's row (newest version) and, under `index`, what the search index holds for it: `name`,
`author`, all its `tags`, `tokens`, `popularity`.

### Download Character Card

```bash
curl "http://localhost:8080/api/card/chub/123456" -o character.png
```

### Get Database Stats

```bash
curl "http://localhost:8080/api/stats"
```

## Development

### Local Development Setup

1. Clone the repository:
```bash
git clone https://github.com/sproutingnerd/char-archive-small_frontend.git
cd char-archive-small_frontend/small_front
```

2. Install dependencies:
```bash
pip install -r requirements.txt
```

3. Set environment variables:
```bash
export DB_HOST=localhost
export DB_PORT=5432
export DB_NAME=char_archive
export DB_USER=char_archive
export DB_PASSWORD=your_password
export ARCHIVE_PATH=/path/to/archive
```

4. Run the Flask app:
```bash
python app.py
```

The app will be available at `http://localhost:5000`

### Tests

```bash
cd small_front
python -m unittest                      # parser and SQL generator; no database needed
```

`test_search_db.py` runs the index build and the search against a real PostgreSQL and compares every result
with an independent in-memory matcher. It needs a throwaway database:

```bash
docker run -d --rm --name archive_test --shm-size=64m -p 127.0.0.1:55432:5432 \
    -e POSTGRES_USER=char_archive -e POSTGRES_PASSWORD=test -e POSTGRES_DB=char_archive postgres:16-alpine
SEARCH_TEST_DB=1 DB_HOST=127.0.0.1 DB_PORT=55432 DB_PASSWORD=test python -m unittest test_search_db
```

`make_test_archive.py` fills an empty database with a synthetic archive (`--cards N`) for trying the page
without the real data.

### Rebuild After Changes

```bash
docker compose build frontend && docker compose up -d frontend
```

### View Logs

```bash
docker compose logs -f frontend
```

## Database Schema

The frontend reads these tables per platform:

| Source | Table | Name | Author |
|--------|-------|------|--------|
| chub | chub_character_def | `name` | `author` |
| generic | generic_character_def | `name` | the card's `creator` |
| booru | booru_character_def | `name` | `author` |
| webring | webring_character_def | `name` | `author` |
| char_tavern | char_tavern_character_def | `name`, else the card's name, else `path` | `author`, else the first part of `path` |
| risuai | risuai_character_def | `name`, else the card's name | `author` |
| nyaime | nyaime_character_def | `name`, else the card's name | `author` |

Content comes from the `definition` column of every table (the text fields under `data`, or the top level for
V1 cards). The other searchable values:

| Value | Where it comes from |
|-------|---------------------|
| Tags | The card's own `data.tags`, then the tags the source site lists for it: `chub_character.data.topics`, `char_tavern_character.data.tags`, `risuai_character.node.tags`, `nyaime_character.node.tags`, `booru_character_def.tags` |
| Token count | `metadata.totalTokens` of the card's row (every card table) |
| Downloads | `chub_character.data.starCount`, `char_tavern_character.data.downloads`, `risuai_character.node.download`, `nyaime_character.node.downloads`; Generic, Webring and Booru cards have no counter |

`build_search_index.py` copies all of this into `card_search_index`, which is what searches read;
see [docs/frontend-guide.md](docs/frontend-guide.md) for its layout.

Each table follows the pattern:
- `{platform}_character` - Scraped metadata with JSON data
- `{platform}_character_def` - Card definitions with:
  - `definition` (JSONB): Character data
  - `raw` (bytea): zlib-compressed original card
  - `image_hash`: MD5 hash for image lookup
  - `metadata` (JSON): Safety ratings and token info

## Image Storage

Images are stored in `archive/hashed-data/` using MD5 hash sharding:

**Path format:** `/{h[0]}/{h[1]}/{h[2]}/{h[3:]}`

**Example:**
- Hash: `54db4830ceab552d4824dd5b016f4b06`
- Path: `/5/4/d/b4830ceab552d4824dd5b016f4b06`

## Troubleshooting

### "The search index has not been built" / "has to be rebuilt"
- Run `docker compose exec frontend python build_search_index.py` and reload the page
- After an update that changes the index layout the index has to be rebuilt once

### "Another search index build is already running"
- Only one build runs at a time. The message says how long the other one has been connected and what it is doing;
  if it is a build you started, let it finish
- A build whose terminal or connection was lost can leave its database session behind, still holding the build
  lock. End it with the `pg_terminate_backend(...)` statement the message prints (restarting PostgreSQL also does it):
  `docker compose exec postgres psql -U char_archive -d char_archive -c "SELECT pg_terminate_backend(<pid>)"`.
  The index in use is not affected, and the next build removes what the interrupted one left

### A search is refused as too broad, or times out
- Phrases, substrings and regexes on card text are checked against the cards themselves; add a tag, a source or a
  rarer word so fewer cards have to be read
- `SEARCH_VERIFY_LIMIT` and `SEARCH_TIMEOUT_MS` raise the limits

### Search returns no results
- Content matches whole words: use `elf*` for "elves", or turn on Content under "Search in"
- Check database connection in logs
- Test database directly: `docker compose exec postgres psql -U char_archive -d char_archive`

### Images not loading
- `ARCHIVE_PATH` in `.env` must be the folder that contains `hashed-data/` (default: `./archive` next to
  `docker-compose.yml`); after changing it run `docker compose up -d frontend`
- Check image hash exists in `archive/hashed-data/`
- Verify file permissions on archive folder

### "required variable ... is missing a value"
- `docker-compose.yml` takes passwords from `.env`: copy `.env.example` to `.env` and fill them in, see
  [step 1](#1-set-up-environment-variables)

### The browser warns about the HTTPS certificate
- Expected for an IP address: the certificate is signed by the proxy itself. Install its root certificate on the
  device or accept the warning, see [HTTPS](#5-https)
- The warning says the certificate is for another name: `SITE_ADDRESS` in `.env` is not the address typed in the
  browser. Correct it and run `docker compose up -d --no-deps caddy`
- An empty or one-line page instead of the site: `docker compose logs --tail 20 caddy` says why. "502" means the
  proxy cannot reach the frontend container (`docker compose ps`)
- With a domain name, `docker compose logs caddy` says why no certificate was issued. The usual causes: the DNS
  record does not point at this server yet, or port 443 does not reach it

### Container keeps restarting
- Check logs: `docker compose logs frontend`
- Ensure PostgreSQL is healthy before frontend starts
- Verify all environment variables are set correctly

### Database connection errors
- Ensure `DB_HOST` matches PostgreSQL service name in docker-compose
- Check database credentials
- Verify PostgreSQL port is accessible

## Project Structure

```
char-archive-small_frontend/
├── README.md                      # This file
├── docker-compose.yml             # Production Docker Compose config
├── .env.example                   # Passwords, addresses, ports, archive folder; copy to .env
├── docker-compose.import.yml      # Docker Compose with DB import
├── caddy/Caddyfile                # HTTPS reverse proxy in front of the frontend
├── init-db.sh                     # Database initialization script
├── docs/                          # Documentation
│   ├── MIGRATION.md               # Server migration guide
│   ├── setup-guide.md             # Complete Docker setup
│   ├── frontend-guide.md          # API and architecture details
│   ├── DATABASE_STRUCTURE.md      # Full database schema
│   └── FILE_STRUCTURE.md          # Image storage layout
└── small_front/                   # Frontend application
    ├── app.py                     # Flask API backend
    ├── search_query.py            # Query language: parser and serializer
    ├── search_sql.py              # Search index layout and SQL generation
    ├── build_search_index.py      # Builds the search index (run once); --inspect
    ├── make_test_archive.py       # Synthetic archive for development and tests
    ├── test_search_query.py       # Tests of the query language
    ├── test_search_sql.py         # Tests of the SQL generator
    ├── test_search_db.py          # End-to-end tests against a throwaway PostgreSQL
    ├── templates/
    │   └── index.html             # Page markup
    ├── static/
    │   ├── css/app.css            # Styles on top of Tailwind
    │   └── js/                    # ES modules: main, state, api, sidebar, results, modal, ...
    ├── requirements.txt           # Python dependencies
    └── Dockerfile                 # Container configuration
```

## Dependencies

- **Flask** 3.0.0 - Web framework
- **flask-cors** 4.0.0 - CORS headers
- **psycopg2-binary** 2.9.9 - PostgreSQL adapter
- **gunicorn** 21.2.0 - Production WSGI server

See `requirements.txt` for complete list.

## Related Documentation

- [Full Setup Guide](docs/setup-guide.md) - Complete Docker setup instructions
- [Frontend Architecture](docs/frontend-guide.md) - Detailed API and schema documentation
- [Database Structure](docs/DATABASE_STRUCTURE.md) - Complete database schema reference
- [File Structure](docs/FILE_STRUCTURE.md) - Image storage and file organization
- [Migration Guide](docs/MIGRATION.md) - Server migration instructions


## Credits

Part of the Character Archive preservation project. Original server and scraper source code:
- [char-archive-server](https://git.evulid.cc/cyberes/char-archive-server)
- [char-archive-scraper](https://git.evulid.cc/cyberes/char-archive-scraper)

