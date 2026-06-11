#!/usr/bin/env bash
# Daily TimescaleDB backup with retention.
#
# Installed as a cron job by infra/cloud-init.yaml (04:15 UTC daily on the VM).
# Manual run:  ./scripts/backup_timescale.sh
# Restore check (dry run, no data touched):  ./scripts/restore_check.sh <dump>
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/apex-trading/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
CONTAINER="${CONTAINER:-apex-timescaledb}"
PGUSER="${POSTGRES_USER:-apex}"
PGDB="${POSTGRES_DB:-apex}"

STAMP="$(date +%F_%H%M%S)"
OUT="$BACKUP_DIR/apex_${STAMP}.dump"

mkdir -p "$BACKUP_DIR"

# Custom format (-Fc): compressed, restorable table-by-table with pg_restore.
docker exec "$CONTAINER" pg_dump -U "$PGUSER" -d "$PGDB" -Fc > "$OUT"

if [ ! -s "$OUT" ]; then
    echo "$(date -Is) ERROR: backup file is empty: $OUT" >&2
    rm -f "$OUT"
    exit 1
fi

# Retention: drop dumps older than RETENTION_DAYS.
find "$BACKUP_DIR" -name 'apex_*.dump' -mtime +"$RETENTION_DAYS" -delete

echo "$(date -Is) backup ok: $OUT ($(du -h "$OUT" | cut -f1))"
