#!/usr/bin/env bash
# The split with a plan based on the news (NOTICIAS.md). Simulated money only.
#
#   sudo bash scripts/noticias.sh instalar   ask for the key, run it now and daily
#   sudo bash scripts/noticias.sh estado     today's plan and how it compares
#   sudo bash scripts/noticias.sh quitar     stop it, keeping its history
#
# It doesn't touch the bot nor the plain split of scripts/cerebro.sh.
set -euo pipefail
umask 077

APEX_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CRON="${NOTICIAS_CRON:-/etc/cron.d/apex-noticias}"
STATE="${NOTICIAS_STATE:-/var/lib/apex-cerebro/noticias.json}"
ENV_FILE="${CEREBRO_ENV:-$APEX_DIR/.env}"
VENV="${NOTICIAS_VENV:-/opt/apex-noticias-venv}"

cd "$APEX_DIR"
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "correlo con sudo"
noticias() {
    mkdir -p "$(dirname "$STATE")"
    PYTHONDONTWRITEBYTECODE=1 flock "$(dirname "$STATE")/lock-noticias" \
        "$VENV/bin/python" -m cerebro.noticias "$1" --state "$STATE" --env "$ENV_FILE"
}

. scripts/modelo.sh

case "${1:-}" in
    instalar)
        [ -f "$ENV_FILE" ] || die "no encuentro $ENV_FILE"
        install_sdk
        ensure_key noticias clave
        # Before the first run, so a source that is down today doesn't leave it off.
        # After the close in New York, and in the morning in case that one failed.
        cat > "$CRON" <<LINES
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
45 11,22 * * * root NOTICIAS_STATE=$STATE NOTICIAS_VENV=$VENV CEREBRO_ENV=$ENV_FILE bash $APEX_DIR/scripts/noticias.sh correr 2>&1 | logger -t apex-noticias
LINES
        chmod 644 "$CRON"
        noticias correr
        echo
        noticias estado
        ;;
    correr | estado) noticias "$1" ;;
    quitar)
        rm -f "$CRON"
        echo "Apagado. La historia queda en $STATE."
        ;;
    *) die "uso: sudo bash scripts/noticias.sh instalar|estado|quitar" ;;
esac
