#!/usr/bin/env bash
# The account of CEREBRO.md, beside the running bot. Never real money.
#
#   sudo bash scripts/cerebro.sh instalar   run it now and twice a day from cron
#   sudo bash scripts/cerebro.sh practica   also trade in Alpaca's paper account
#   sudo bash scripts/cerebro.sh estado     how it is doing
#   sudo bash scripts/cerebro.sh detalle    the same, and what each rule asks for
#   sudo bash scripts/cerebro.sh rearmar    invest again after the brake
#   sudo bash scripts/cerebro.sh quitar     stop it, keeping its history
#
# It doesn't touch the bot's containers, database or settings: it only reads the
# Alpaca and Telegram keys from the same .env.
set -euo pipefail
umask 077

APEX_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CRON="${CEREBRO_CRON:-/etc/cron.d/apex-cerebro}"
PRACTICE_CRON="$CRON-practica"
STATE="${CEREBRO_STATE:-/var/lib/apex-cerebro/estado.json}"
ENV_FILE="${CEREBRO_ENV:-$APEX_DIR/.env}"

cd "$APEX_DIR"
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "correlo con sudo"
cerebro() {
    mkdir -p "$(dirname "$STATE")"
    # One at a time: re-arming must not overlap the daily run.
    PYTHONDONTWRITEBYTECODE=1 flock "$(dirname "$STATE")/lock" \
        python3 -m cerebro "$1" --state "$STATE" --env "$ENV_FILE"
}

case "${1:-}" in
    instalar)
        [ -f "$ENV_FILE" ] || die "no encuentro $ENV_FILE"
        cerebro correr
        # Twice a day, after the close in New York and again in the morning in
        # case the first one failed. A run with nothing new changes nothing.
        cat > "$CRON" <<LINES
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
30 11,22 * * * root CEREBRO_STATE=$STATE CEREBRO_ENV=$ENV_FILE bash $APEX_DIR/scripts/cerebro.sh correr 2>&1 | logger -t apex-cerebro
LINES
        chmod 644 "$CRON"
        echo
        cerebro estado
        grep -q '^TELEGRAM_BOT_TOKEN=.' "$ENV_FILE" && grep -q '^TELEGRAM_CHAT_ID=.' "$ENV_FILE" ||
            echo "Sin Telegram en .env no llegan avisos: mirá el estado cada tanto."
        ;;
    practica)
        [ -f "$CRON" ] || die "primero: sudo bash scripts/cerebro.sh instalar"
        cerebro practica
        # Every ten minutes around the close, in UTC. The program looks at Alpaca's
        # clock and trades once, in the last twenty minutes of the session.
        cat > "$PRACTICE_CRON" <<LINES
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
*/10 16-20 * * 1-5 root CEREBRO_STATE=$STATE CEREBRO_ENV=$ENV_FILE bash $APEX_DIR/scripts/cerebro.sh operar 2>&1 | logger -t apex-cerebro
LINES
        chmod 644 "$PRACTICE_CRON"
        echo "Listo. Opera ahí sola, cerca del cierre de cada rueda."
        ;;
    correr | operar | estado | detalle | rearmar) cerebro "$1" ;;
    quitar)
        rm -f "$CRON" "$PRACTICE_CRON"
        echo "Apagado. La historia queda en $STATE."
        ;;
    *) die "uso: sudo bash scripts/cerebro.sh instalar|practica|estado|detalle|rearmar|quitar" ;;
esac
