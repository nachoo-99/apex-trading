#!/usr/bin/env bash
# Bring .env, database and models back from the encrypted backups.
# Called by `install.sh --restore`; it stops if this machine already has trades.
#
#   sudo scripts/restore.sh              latest backup
#   sudo SNAPSHOT=1a2b3c4d scripts/restore.sh   an older one (restic snapshots)
set -euo pipefail
umask 077

APEX_DIR="${APEX_DIR:-/opt/apex-trading}"
BACKUP_ENV="${BACKUP_ENV:-/etc/apex-backup.env}"
STAGE="${STAGE:-/var/lib/apex-backup}"
OUT="$(mktemp -d)"
trap 'rm -rf "$OUT"' EXIT

cd "$APEX_DIR"
# shellcheck disable=SC1090
. "$BACKUP_ENV"
compose() { docker compose -f docker-compose.slim.yml "$@"; }
psql_db() { docker exec -i apex-timescaledb psql -U "$user" -v ON_ERROR_STOP=1 -qtA "$@"; }

if docker volume inspect apex_timescale_data >/dev/null 2>&1; then
    echo "ERROR: esta máquina ya tiene una base de APEX. Para reemplazarla, borrala antes con:" >&2
    echo "  cd $APEX_DIR && docker compose -f docker-compose.slim.yml down -v" >&2
    exit 1
fi

restic restore "${SNAPSHOT:-latest}" --host apex --tag apex --target "$OUT" >/dev/null
data="$OUT$STAGE"
[ -s "$data/db.dump" ] || { echo "ERROR: el backup no trae la base" >&2; exit 1; }

install -m 600 "$data/env" .env
if ! grep -q '^TIMESCALE_IMAGE=' .env; then
    echo "TIMESCALE_IMAGE=$(cat "$data/timescale_image")" >> .env
fi
user="$(grep '^POSTGRES_USER=' .env | tail -1 | cut -d= -f2-)"
db="$(grep '^POSTGRES_DB=' .env | tail -1 | cut -d= -f2-)"

compose up -d --wait timescaledb
# schema.sql already ran on the empty volume: start from a clean database.
psql_db -d postgres -c "DROP DATABASE \"$db\"" -c "CREATE DATABASE \"$db\""
psql_db -d "$db" -c "CREATE EXTENSION IF NOT EXISTS timescaledb" \
    -c "SELECT timescaledb_pre_restore()" >/dev/null
docker exec -i apex-timescaledb pg_restore -U "$user" -d "$db" --exit-on-error < "$data/db.dump"
psql_db -d "$db" -c "SELECT timescaledb_post_restore()" -c "ANALYZE" >/dev/null

# Models: fill the volume through a stopped container.
compose create --build apex-trader
docker cp -q "$data/models_store/." apex-trader:/app/models_store/

if [ -f "$data/cerebro.json" ]; then
    install -D -m 600 "$data/cerebro.json" /var/lib/apex-cerebro/estado.json
    echo "Para volver a prender el cerebro: sudo bash $APEX_DIR/scripts/cerebro.sh instalar"
    echo "Si la IA hacía trades, además: sudo bash $APEX_DIR/scripts/cerebro.sh ia"
fi
if [ -f "$data/practica.json" ]; then
    install -D -m 600 "$data/practica.json" /var/lib/apex-cerebro/practica.json
    echo "Y su cuenta de práctica: sudo bash $APEX_DIR/scripts/cerebro.sh practica"
fi
if [ -f "$data/noticias.json" ]; then
    install -D -m 600 "$data/noticias.json" /var/lib/apex-cerebro/noticias.json
    echo "Para volver a prender el plan con noticias: sudo bash $APEX_DIR/scripts/noticias.sh instalar"
fi

echo "Restaurado del $(date -r "$data/db.dump" '+%F %T'): $(psql_db -d "$db" -c 'SELECT count(*) FROM orders') órdenes, $(psql_db -d "$db" -c 'SELECT count(*) FROM trades') trades."
