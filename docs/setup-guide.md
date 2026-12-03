# Character Archive Database Setup Guide

This guide documents the setup of PostgreSQL and pgAdmin using Docker Compose for the Character Archive project.

## Overview

The setup includes:
- **PostgreSQL 16 Alpine** - Database server
- **pgAdmin 4** - Web-based database management tool
- **Frontend** - Flask/Tailwind search interface
- **Persistent local storage** in `db_data/` folder

## Prerequisites

- Docker Engine (20.10+)
- Docker Compose (v2.0+)
- At least 20GB free disk space (for database)

## Quick Start

### 1. Start the Services

```bash
cd /mnt/char-archive
cp .env.example .env        # passwords, addresses and ports; fill it in first
docker compose up -d
```

### 2. Verify Services are Running

```bash
docker compose ps
```

Both services should show `healthy` or `running` status.

### 3. Access pgAdmin

1. Open `http://localhost:5050` in your browser
2. Login with `PGADMIN_DEFAULT_EMAIL` and `PGADMIN_DEFAULT_PASSWORD` from `.env`
3. Add a new server connection (see below)

## Service Details

### PostgreSQL Container

| Property | Value |
|----------|-------|
| Container Name | `char_archive_db` |
| Image | `postgres:16-alpine` |
| Internal Port | `5432` |
| External Port | `5432` on `127.0.0.1` (`POSTGRES_BIND`, `POSTGRES_PORT` in `.env`) |
| Data Volume | `./db_data/postgres` |

### pgAdmin Container

| Property | Value |
|----------|-------|
| Container Name | `char_archive_pgadmin` |
| Image | `dpage/pgadmin4:latest` |
| Internal Port | `80` |
| External Port | `5050` on `127.0.0.1` (`PGADMIN_BIND`, `PGADMIN_PORT` in `.env`) |
| Data Volume | `./db_data/pgadmin` |

## Connecting to PostgreSQL from pgAdmin

1. Click "Add New Server"
2. **General tab**: Enter a name (e.g., "Character Archive")
3. **Connection tab**:
   - Host: `postgres`
   - Port: `5432`
   - Maintenance database: `char_archive`
   - Username: `char_archive`
   - Password: `POSTGRES_PASSWORD` from `.env`
4. Click "Save"

## Common Commands

### Start services
```bash
docker compose up -d
```

### Stop services
```bash
docker compose down
```

### View logs
```bash
docker compose logs -f
docker compose logs -f postgres
docker compose logs -f pgadmin
```

### Connect via psql (from host)
```bash
psql -h localhost -p 5432 -U char_archive -d char_archive
```

### Connect via psql (from container)
```bash
docker compose exec postgres psql -U char_archive -d char_archive
```

### Reset database (delete all data)
```bash
docker compose down
sudo rm -rf db_data/postgres db_data/pgadmin
mkdir -p db_data/postgres db_data/pgadmin
docker compose up -d
```

## Database Import (Manual)

The database has already been imported from `database.dump`. If you need to re-import or import on a fresh setup, use the backup compose file which includes auto-import functionality.

### Using the Backup Compose File (with auto-import)

A backup of the docker-compose.yml with database import capability is stored at `docs/docker-compose.yml.backup`. This version includes:
- Mounting of `database.dump` file
- Mounting of `init-db.sh` script for automatic restoration

To use it for a fresh import:
```bash
docker compose down
sudo rm -rf db_data/postgres db_data/pgadmin
mkdir -p db_data/postgres db_data/pgadmin
cp docs/docker-compose.yml.backup docker-compose.yml
docker compose up -d
docker compose logs -f postgres  # Watch import progress
```

After import completes, restore the production compose file:
```bash
# Copy current (production) compose back
# Or simply remove the import volume mounts manually
```

### Manual Import with pg_restore

If you prefer to import manually:
```bash
# Ensure postgres is running
docker compose up -d postgres

# Run pg_restore
docker compose exec -T postgres pg_restore \
  -U char_archive \
  -d char_archive \
  -v /path/to/database.dump
```

### About the Original Dump

The dump was originally created with:
```bash
pg_dump -F c -O -x char_archive -Z 9 -f database.dump
```

- `-F c` - Custom format (compressed)
- `-O` - No owner
- `-x` - No privileges
- `-Z 9` - Maximum compression

## Troubleshooting

### "Connection refused" errors
Wait for PostgreSQL health check to pass:
```bash
docker compose ps
```
The `postgres` service should show `healthy` status.

### pgAdmin can't connect to PostgreSQL
- Use `postgres` as hostname (not `localhost`)
- Ensure PostgreSQL container is healthy
- Check the password against `POSTGRES_PASSWORD` in `.env`

### Out of disk space
Ensure at least 20GB free space for the expanded database.

### Collation version warnings
If you see warnings about collation versions, you can silence them with:
```bash
docker compose exec postgres psql -U char_archive -d char_archive \
  -c "UPDATE pg_database SET datcollversion = NULL WHERE datname = 'char_archive';"
```

## File Structure

```
/mnt/char-archive/
├── docker-compose.yml          # Docker Compose configuration (production)
├── database.dump               # PostgreSQL dump file (for reference/re-import)
├── .env                        # Passwords, addresses and ports (not committed; see .env.example)
├── init-db.sh                  # Database initialization script (for re-import)
├── CLAUDE.md                   # Project overview for AI assistants
├── db_data/                    # Persistent storage (bind mounts)
│   ├── postgres/               # PostgreSQL data files
│   └── pgadmin/                # pgAdmin configuration
├── small_front/                # Frontend application
│   ├── app.py                  # Flask API backend
│   ├── templates/
│   │   └── index.html          # Tailwind CSS frontend
│   ├── requirements.txt        # Python dependencies
│   └── Dockerfile              # Container configuration
├── docs/
│   ├── setup-guide.md          # This documentation
│   ├── frontend-guide.md       # Frontend API and architecture
│   ├── migration-guide.md      # Server migration instructions
│   ├── docker-compose.yml.backup  # Compose file with import capability
│   └── backups/                # Frontend backups
└── archive/                    # Character images (hashed-data/)
```

## Security Considerations

- Passwords live in `.env`, which is not committed (`.gitignore`); choose your own
- PostgreSQL and pgAdmin are opened on `127.0.0.1` unless `.env` says otherwise; keep them off public addresses
- Docker opens published ports past `ufw`

## Change Log

### January 3, 2026
- Initial setup with PostgreSQL 16 Alpine and pgAdmin 4
- Changed from Docker-managed volumes to local bind mounts (`db_data/`)
- Fixed pgAdmin email validation (changed from `.local` to `.dev` domain)
- Removed auto-import from production compose file (database already imported)
- Created backup compose file with import capability for future use
- Added Flask/Tailwind frontend for character search
- Frontend features: search, pagination, source filtering, character details modal
- Added text cleaning to strip character card JSON formatting
- UI polish: animations, gradients, custom scrollbars, hover effects
- Created migration guide for server transfers
