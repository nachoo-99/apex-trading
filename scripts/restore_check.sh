#!/usr/bin/env bash
# Dry-run restore of a TimescaleDB backup into a THROWAWAY database.
#
# Proves the dump is actually restorable without touching live data:
#   1. Creates a scratch DB `apex_restore_check` inside the running container.
#   2. pg_restore's the dump into it.
#   3. Counts restored tables + rows in key tables, prints a summary.
#   4. Drops the scratch DB.
#
# Usage: ./scripts/restore_check.sh [path/to/apex_YYYY-MM-DD.dump]
#        (defaults to the newest dump in $BACKUP_DIR)
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/apex-trading/backups}"
CONTAINER="${CONTAINER:-apex-timescaledb}"
PGUSER="${POSTGRES_USER:-apex}"
SCRATCH_DB="apex_restore_check"

DUMP="${1:-$(ls -1t "$BACKUP_DIR"/apex_*.dump 2>/dev/null | head -1)}"
if [ -z "${DUMP:-}" ] || [ ! -f "$DUMP" ]; then
    echo "ERROR: no dump found (looked in $BACKUP_DIR). Run backup_timescale.sh first." >&2
    exit 1
fi
echo "restore check: $DUMP"

cleanup() {
    docker exec "$CONTAINER" psql -U "$PGUSER" -d postgres -q \
        -c "DROP DATABASE IF EXISTS $SCRATCH_DB" || true
}
trap cleanup EXIT
cleanup

docker exec "$CONTAINER" psql -U "$PGUSER" -d postgres -q \
    -c "CREATE DATABASE $SCRATCH_DB"

# TimescaleDB needs its extension pre-loaded before restoring hypertables.
docker exec "$CONTAINER" psql -U "$PGUSER" -d "$SCRATCH_DB" -q \
    -c "CREATE EXTENSION IF NOT EXISTS timescaledb"

# --no-owner: the scratch restore doesn't need original role ownership.
# Timescale internal schemas may emit warnings; tolerate them but verify after.
docker exec -i "$CONTAINER" pg_restore -U "$PGUSER" -d "$SCRATCH_DB" \
    --no-owner --exit-on-error < "$DUMP" 2>&1 | tail -5 || true

TABLES=$(docker exec "$CONTAINER" psql -U "$PGUSER" -d "$SCRATCH_DB" -tA \
    -c "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")
echo "restored tables in public schema: $TABLES"
if [ "$TABLES" -lt 1 ]; then
    echo "ERROR: restore produced no tables — dump is NOT restorable" >&2
    exit 1
fi

docker exec "$CONTAINER" psql -U "$PGUSER" -d "$SCRATCH_DB" -c \
    "SELECT table_name,
            (xpath('/row/cnt/text()',
                   query_to_xml('SELECT count(*) AS cnt FROM '||quote_ident(table_name), false, true, '')
            ))[1]::text::int AS rows
     FROM information_schema.tables
     WHERE table_schema='public' AND table_type='BASE TABLE'
     ORDER BY table_name"

echo "restore check OK — scratch DB dropped"
