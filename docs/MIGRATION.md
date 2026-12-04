# Character Archive Migration Guide

This guide explains how to migrate the Character Archive to another server.

## What You Need to Transfer

### Required Files and Folders

| Item | Size (approx) | Description |
|------|---------------|-------------|
| `docker-compose.yml` | 2KB | Docker service configuration |
| `.env.example`, `.env` | 1KB | Passwords, addresses and ports (`.env` holds the server's own; create it from the example if there is none) |
| `caddy/` | 1KB | HTTPS reverse proxy configuration |
| `small_front/` | ~50KB | Frontend application code |
| `archive/` | Varies | Character images and data files |
| `database.dump` | ~11GB | PostgreSQL database dump |

### Optional Files

| Item | Description |
|------|-------------|
| `docs/` | Documentation |
| `init-db.sh` | Database import script |
| `CLAUDE.md` | Project overview |

## Migration Steps

### Step 1: Prepare the New Server

```bash
# Install Docker and Docker Compose
# (Follow Docker's official installation guide for your OS)

# Create project directory
mkdir -p /path/to/char-archive
cd /path/to/char-archive
```

### Step 2: Transfer Files

**Option A: Using rsync (recommended for large transfers)**
```bash
# From the source server
rsync -avz --progress \
  /mnt/char-archive/docker-compose.yml \
  /mnt/char-archive/.env.example \
  /mnt/char-archive/caddy \
  /mnt/char-archive/small_front/ \
  /mnt/char-archive/archive/ \
  /mnt/char-archive/database.dump \
  /mnt/char-archive/init-db.sh \
  user@new-server:/path/to/char-archive/
```

**Option B: Using scp**
```bash
scp -r docker-compose.yml .env.example caddy/ small_front/ archive/ database.dump init-db.sh \
  user@new-server:/path/to/char-archive/
```

**Option C: Using tar + transfer**
```bash
# On source server - create archive (excluding db_data)
tar -cvzf char-archive-backup.tar.gz \
  --exclude='db_data' \
  docker-compose.yml .env.example caddy/ small_front/ archive/ database.dump init-db.sh docs/

# Transfer the archive
scp char-archive-backup.tar.gz user@new-server:/path/to/

# On new server - extract
cd /path/to/char-archive
tar -xvzf ../char-archive-backup.tar.gz
```

### Step 3: Update Configuration

Passwords, addresses and ports are not in `docker-compose.yml`; they come from the `.env` file next to it.
Create it on the new server (or copy the old server's) and set what differs there:

```bash
cp .env.example .env
nano .env
```

```bash
POSTGRES_PASSWORD=...         # choose before the first start; the import creates the database with it
PGADMIN_DEFAULT_EMAIL=...     # pgAdmin login
PGADMIN_DEFAULT_PASSWORD=...
ARCHIVE_PATH=./archive        # where the archive folder is on the new server
SITE_ADDRESS=YOUR_NEW_IP      # what people type for HTTPS: the new server's address or a domain name
FRONTEND_PORT=8080            # plain HTTP
HTTPS_PORT=8081               # HTTPS
```

PostgreSQL and pgAdmin are opened on the server itself only (`127.0.0.1`) unless `POSTGRES_BIND` /
`PGADMIN_BIND` say otherwise; `.env.example` explains every setting.

The passwords are only read on the first start of PostgreSQL and pgAdmin. To change the database password
later: `ALTER USER char_archive PASSWORD '...'` in `psql`, then the same value in `.env`.

### Step 4: Create Data Directories

```bash
mkdir -p db_data/postgres db_data/pgadmin
```

### Step 5: Import the Database

**Option A: Using the import compose file**

If you have `docs/docker-compose.yml.backup`:
```bash
cp docs/docker-compose.yml.backup docker-compose.yml.import

# Edit to update IP addresses
nano docker-compose.yml.import

# Start with import configuration
docker compose -f docker-compose.yml.import up -d

# Watch import progress
docker compose -f docker-compose.yml.import logs -f postgres
```

**Option B: Manual import**
```bash
# Start only PostgreSQL first
docker compose up -d postgres

# Wait for it to be healthy
docker compose ps

# Import the database
docker compose exec -T postgres pg_restore \
  -U char_archive \
  -d char_archive \
  -v < database.dump

# Or if database.dump is inside the container:
docker compose cp database.dump postgres:/tmp/
docker compose exec postgres pg_restore \
  -U char_archive \
  -d char_archive \
  -v /tmp/database.dump
```

### Step 6: Start All Services

```bash
docker compose up -d
```

### Step 7: Verify the Migration

```bash
# Check all containers are running
docker compose ps

# Test the frontend
curl "http://YOUR_IP:8080/api/stats"

# Test search
curl "http://YOUR_IP:8080/api/search?q=test"
```

## Quick Migration Checklist

- [ ] Transfer `docker-compose.yml`, `.env.example` and `caddy/`
- [ ] Transfer `small_front/` folder
- [ ] Transfer `archive/` folder
- [ ] Transfer `database.dump`
- [ ] Transfer `init-db.sh` (optional)
- [ ] Create `db_data/postgres` and `db_data/pgadmin` directories
- [ ] Set the passwords and the new server's addresses and ports in `.env`
- [ ] Import database
- [ ] Start all services
- [ ] Verify frontend works
- [ ] Verify search works
- [ ] Verify images load

## Alternative: Export Running Database

If migrating from a running instance (instead of using the original dump):

```bash
# On source server - create fresh dump
docker compose exec postgres pg_dump \
  -U char_archive \
  -d char_archive \
  -F c -Z 9 \
  > database-export.dump

# Transfer this new dump to the new server
```

## Troubleshooting

### Database import fails
- Ensure PostgreSQL container is healthy before importing
- Check available disk space (need ~20GB+ for expanded database)
- Verify the dump file transferred completely (check file size)

### Frontend can't connect to database
- Wait for PostgreSQL health check to pass
- Verify `DB_HOST: postgres` in frontend environment
- Check database credentials match

### Images not loading
- Verify `archive/` folder transferred completely
- Check `ARCHIVE_PATH` in `.env`: it must be the folder that contains `hashed-data/` (default `./archive`)
- Ensure read permissions on archive folder

### Port binding errors
- Check if ports 5432, 5050, 8080 and 8081 are available, or pick others in `.env`
- A `*_BIND` address in `.env` must be one of the server's own addresses
- Try `0.0.0.0` (every address) or `127.0.0.1` (the server itself) instead of a specific address

## Estimated Transfer Sizes

| Component | Compressed | Uncompressed |
|-----------|------------|--------------|
| database.dump | ~11GB | ~20GB+ (after import) |
| archive/ | Varies | Varies |
| small_front/ | ~50KB | ~50KB |
| docker-compose.yml | ~2KB | ~2KB |

## Minimum Server Requirements

- **CPU**: 2+ cores recommended
- **RAM**: 4GB minimum, 8GB+ recommended
- **Storage**: 50GB+ (depends on archive size)
- **Docker**: Version 20.10+
- **Docker Compose**: Version 2.0+
