# Database Structure

No migrations or DDL are present in the repo. The Postgres tables and columns below were read from the real
archive database on 2026-12-03 (`python build_search_index.py --inspect`); what the columns mean is inferred from
the original backend code and from sampled values. The MySQL part is still inferred from code only.

## Datastores

- **Postgres**: main archive database (configured as `char_archive`)
- **MySQL**: a small frontend message table used by `backend/frontend-msg.py`

## Postgres: Core Patterns

- **Versioned definition tables** (`*_character_def`) store card definitions plus the original raw card bytes.
  - A card can be stored in several versions: one row per version, told apart by `added` and `increment`.
    Queries pick the newest with `ORDER BY added DESC LIMIT 1`. Of the 661,531 stored rows, 419,367 are distinct
    cards; the rest are older versions (mostly Chub: 541,030 rows for 309,533 cards).
  - `definition` is JSONB (card data in parsed form).
  - `raw` is compressed bytes of the original card data (zlib).
  - `metadata` is JSONB with `totalTokens` (number) and `safety` (an object with `bad_shit` and `categories`).
- **Site tables** (`*_character`) store what the platform itself said about a card, in a JSON `data` / `node`
  column: counters, tags, flags. They join to the definition table on `id` (`path` for Character Tavern).
- **Images** are referenced by `image_hash` and live in the hashed file tree documented in `FILE_STRUCTURE.md`.
- **Hidden**: several tables have a `hidden` boolean (no row has it set in this archive), and there is a
  separate small `hidden` table (`table`, `id`).

## Postgres: Tables and Columns

Row counts are those of the archive on 2026-12-03.

### Chub

- `chub_character` (309,536 rows): `author`, `name`, `id` integer, `data` jsonb, `chats` jsonb, `ratings` jsonb,
  `updated`, `added`, `source`, `metadata` jsonb, `hidden`
  - `data` keys include `starCount`, `nChats`, `nMessages`, `n_favorites`, `rating`, `ratingCount`, `forksCount`,
    `nTokens`, `topics` (tags), `nsfw_image`, `tagline`, `description`, `fullPath`, `createdAt`, `lastActivityAt`
- `chub_character_def` (541,030 rows, 309,533 distinct `id`): `author`, `name`, `id` integer, `full_path`,
  `definition` jsonb, `raw` bytea, `image_hash`, `original_card_hash`, `added`, `source`, `metadata` jsonb,
  `increment`
- `chub_lorebook` (9,827 rows): `author`, `name`, `id` integer, `data` jsonb, `ratings` jsonb, `updated`, `added`,
  `source`, `hidden`
- `chub_lorebook_def` (31,399 rows): `author`, `name`, `id` integer, `full_path`, `definition` jsonb, `raw` bytea,
  `image_hash`, `added`, `metadata` jsonb, `source`, `increment`
- `chub_user` (50,905 rows): `username`, `id` integer, `data` jsonb, `image_hash`, `updated`, `added`, `source`

### Generic

- `generic_character_def` (85,156 rows, one per `card_data_hash`): `card_data_hash`, `name`, `definition` jsonb,
  `raw` bytea, `image_hash`, `summary`, `tagline`, `added`, `metadata` jsonb, `source`, `source_url`, `hidden`,
  `increment`

### Webring

- `webring_character_def` (1,693 rows, one per `card_data_hash`): `card_data_hash`, `name`, `author`,
  `definition` jsonb, `raw` bytea, `image_hash`, `tagline`, `summary`, `added`, `metadata` jsonb, `source`,
  `source_url`, `hidden`, `increment`

### Booru

- `booru_character_def` (2,339 rows, one per `id`): `author`, `name`, `id` text, `definition` jsonb, `raw` bytea,
  `comments` jsonb, `tags` text[], `image_hash`, `tagline`, `summary`, `metadata` jsonb, `created`, `added`,
  `source`, `hidden`
  - `metadata` also has `safe` (a string such as `safe`)

### Nyaime

- `nyaime_character` (759 rows): `author`, `name`, `id` integer, `node` jsonb, `metadata` jsonb, `added`,
  `updated`, `source`, `hidden`
  - `node` keys include `downloads`, `tags`, `comments`, `tagline`, `description`, `content`
- `nyaime_character_def` (3,139 rows, 759 distinct `id`): `author`, `name`, `id` integer, `definition` jsonb,
  `raw` bytea, `image_hash`, `original_card_hash`, `metadata` jsonb, `added`, `source`, `increment`
- `nyaime_user` (166 rows): `name`, `id`, `bio`, `discussions`, `questions`, `prompts`, `requests`, `meta`,
  `is_guest`, `added`, `updated`

### Risuai

- `risuai_character` (5,162 rows): `author`, `name`, `id` text, `node` jsonb, `comments` jsonb, `metadata` jsonb,
  `added`, `updated`, `source`, `hidden`
  - `node` keys include `download`, `tags`, `desc`, `authorname`, `license`, `hasLore`, `hidden`
- `risuai_character_def` (7,886 rows, 5,162 distinct `id`): `author`, `name`, `id` text, `definition` jsonb,
  `raw` bytea, `image_hash`, `original_card_hash`, `metadata` jsonb, `added`, `source`, `increment`
- `risuai_user` (1,027 rows): `username`, `description`, `added`, `updated`

### Character Tavern

- `char_tavern_character` (14,725 rows): `author`, `name`, `path`, `data` jsonb, `reviews` jsonb, `updated`,
  `metadata` jsonb
  - `data` keys include `downloads`, `likes`, `messages`, `views`, `isNSFW`, `contentWarnings`, `tags`,
    `tagline`, `inChatName`, `createdAt`, `lastUpdateAt`
- `char_tavern_character_def` (20,288 rows, 14,725 distinct `path`): `author`, `name`, `path`,
  `definition` jsonb, `raw` bytea, `image_hash`, `original_card_hash`, `added`, `metadata` jsonb, `increment`
- `char_tavern_user` (2,588 rows): `username`, `views`, `downloads`, `bio`, `image_hash`, `updated`, `added`

### Other Tables

- `hidden`: `table`, `id`
- `embedding_summaries` (137,880 rows): `id` (string, doc hash), `summary`
- `aicg_chronicles` (70 rows): `id_hash`, `text`, `url`, `timestamp`
- `stored_rentry_links` (5,829 rows): `url`, `added`
- `card_search_index`, `card_search_tags`, `card_search_authors`: built by this frontend
  (`small_front/build_search_index.py`), see `frontend-guide.md`

## MySQL: Frontend Message

From `backend/frontend-msg.py`:

- `message`
  - `id` (auto-increment PK)
  - `title`
  - `message`
  - `msg_type`
  - `active` (boolean)

## Notes for Re-Implementing

- Many routes expect JSON shape in `definition` and `data`/`node` fields. The exact JSON structures come from the scraped sources.
- Versioning is per-card: selecting the latest by `added` is standard for definitions and images.
- The moderation pipeline expects a `metadata.safety` JSON object and a `hidden` flag on the site table.
