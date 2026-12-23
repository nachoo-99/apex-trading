#!/usr/bin/env bash
# Encrypted backup of everything APEX needs to live on another machine:
# database, .env, trained models and the versions in use.
#
# Runs every 2 hours from cron (scripts/install.sh): hourly would go over the
# 10,000 monthly writes and listings of the free storage plan. Manual run:
#   sudo /opt/apex-trading/scripts/backup_offsite.sh
# Keeps the last 48, 90 daily and every monthly copy (1200 = a hundred years).
set -euo pipefail
umask 077

APEX_DIR="${APEX_DIR:-/opt/apex-trading}"
BACKUP_ENV="${BACKUP_ENV:-/etc/apex-backup.env}"
STAGE="${STAGE:-/var/lib/apex-backup}"

cd "$APEX_DIR"
env_value() { grep "^$1=" .env | tail -1 | cut -d= -f2-; }

on_error() {
    echo "$(date -Is) ERROR: backup failed" >&2
    local token chat
    token="$(env_value TELEGRAM_BOT_TOKEN || true)"
    chat="$(env_value TELEGRAM_CHAT_ID || true)"
    if [ -n "$token" ] && [ -n "$chat" ]; then
        # The URL carries the token: pass it on stdin, not in the arguments.
        printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token" |
            curl -fsS -m 20 -K - --data-urlencode "chat_id=$chat" \
                --data-urlencode "text=APEX: falló el backup en $(hostname)" >/dev/null || true
    fi
}
trap on_error ERR

# One at a time: a slow upload must not overlap the next run.
exec 9>/run/lock/apex-backup.lock
flock -n 9 || { echo "another backup is running"; exit 0; }

# shellcheck disable=SC1090
. "$BACKUP_ENV"
user="$(env_value POSTGRES_USER)"
db="$(env_value POSTGRES_DB)"

rm -rf "${STAGE:?}"
mkdir -p "$STAGE"

# -Z0: restic compresses and deduplicates better on uncompressed data.
# TimescaleDB always triggers a harmless circular-foreign-key warning; show
# what pg_dump says only when it fails.
if ! docker exec apex-timescaledb pg_dump -U "$user" -d "$db" -Fc -Z0 \
    > "$STAGE/db.dump" 2> "$STAGE/pg_dump.log"; then
    cat "$STAGE/pg_dump.log" >&2
    false
fi
rm -f "$STAGE/pg_dump.log"
[ -s "$STAGE/db.dump" ]
docker cp -q apex-trader:/app/models_store "$STAGE/models_store" 2>/dev/null || mkdir -p "$STAGE/models_store"
cp .env "$STAGE/env"
# The passive split's simulation, if it is installed (scripts/cerebro.sh).
if [ -f /var/lib/apex-cerebro/estado.json ]; then
    cp /var/lib/apex-cerebro/estado.json "$STAGE/cerebro.json"
fi
if [ -f /var/lib/apex-cerebro/tendencia.json ]; then
    cp /var/lib/apex-cerebro/tendencia.json "$STAGE/tendencia.json"
fi
if [ -f /var/lib/apex-cerebro/noticias.json ]; then
    cp /var/lib/apex-cerebro/noticias.json "$STAGE/noticias.json"
fi
docker inspect apex-timescaledb --format '{{.Config.Image}}' > "$STAGE/timescale_image"
git rev-parse HEAD > "$STAGE/commit"

restic backup --quiet --host apex --tag apex "$STAGE"
# Clean up in the first run of the day, and free the space on Sundays.
if [ "$(date +%H)" -lt 2 ]; then
    restic forget --quiet --host apex --tag apex \
        --keep-last 48 --keep-daily 90 --keep-monthly 1200
    if [ "$(date +%u)" = 7 ]; then
        restic prune --quiet
        restic check --quiet
    fi
fi
rm -rf "${STAGE:?}"
echo "$(date -Is) backup ok"
