#!/usr/bin/env bash
# The account of CEREBRO.md, beside the running bot. Never real money.
#
#   sudo bash scripts/cerebro.sh instalar   run it now and twice a day from cron
#   sudo bash scripts/cerebro.sh practica   also trade in Alpaca's paper account
#   sudo bash scripts/cerebro.sh ia         let a model trade a small part (simulated)
#   sudo bash scripts/cerebro.sh ia-apagar  stop it: closes its trades at the next opening
#   sudo bash scripts/cerebro.sh empresas   keep six good companies for years (simulated)
#   sudo bash scripts/cerebro.sh empresas-apagar   stop it: sells them at the next close
#   sudo bash scripts/cerebro.sh estado     how it is doing
#   sudo bash scripts/cerebro.sh detalle    the same, and what each rule asks for
#   sudo bash scripts/cerebro.sh rearmar    invest again after the brake
#   sudo bash scripts/cerebro.sh riesgo arriesgado|normal   how much Bitcoin it may hold
#   sudo bash scripts/cerebro.sh aporte 200 ana|cancelar   add (simulated) dollars, and whose
#   sudo bash scripts/cerebro.sh quitar     stop it, keeping its history
#
# It doesn't touch the bot's containers, database or settings: it only uses the keys
# in the same .env, where ``ia`` and ``empresas`` add the one for
# Anthropic, and ``empresas`` the contact that the SEC asks for.
set -euo pipefail
umask 077

APEX_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CRON="${CEREBRO_CRON:-/etc/cron.d/apex-cerebro}"
PRACTICE_CRON="$CRON-practica"
TRADER_CRON="$CRON-ia"
COMPANIES_CRON="$CRON-empresas"
STATE="${CEREBRO_STATE:-/var/lib/apex-cerebro/estado.json}"
ENV_FILE="${CEREBRO_ENV:-$APEX_DIR/.env}"
VENV="${NOTICIAS_VENV:-/opt/apex-noticias-venv}"

cd "$APEX_DIR"
die() { echo "ERROR: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "correlo con sudo"
cerebro() {
    mkdir -p "$(dirname "$STATE")"
    # One at a time: re-arming must not overlap the daily run.
    PYTHONDONTWRITEBYTECODE=1 flock "$(dirname "$STATE")/lock" \
        python3 -m cerebro "$@" --state "$STATE" --env "$ENV_FILE"
}
trader() {
    # The same lock: both write the account.
    PYTHONDONTWRITEBYTECODE=1 flock "$(dirname "$STATE")/lock" \
        "$VENV/bin/python" -m cerebro.trader "$1" --state "$STATE" --env "$ENV_FILE"
}
chooser() {
    PYTHONDONTWRITEBYTECODE=1 flock "$(dirname "$STATE")/lock" \
        "$VENV/bin/python" -m cerebro.chooser "$1" --state "$STATE" --env "$ENV_FILE"
}
ask_contact() {
    local contact tmp
    echo "La SEC pide saber quién consulta. Se guarda solo en este servidor."
    read -r -p "Nombre y mail, por ejemplo Ana Perez ana@ejemplo.com: " contact </dev/tty
    tmp="$(mktemp "$ENV_FILE.XXXXXX")"
    grep -v '^SEC_CONTACTO=' "$ENV_FILE" > "$tmp" || true
    printf 'SEC_CONTACTO=%s\n' "$contact" >> "$tmp"
    mv "$tmp" "$ENV_FILE"
}
. scripts/modelo.sh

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
    ia)
        [ -f "$CRON" ] || die "primero: sudo bash scripts/cerebro.sh instalar"
        install_sdk
        ensure_key trader clave
        trader prender
        # After the account is up to date, and in the morning in case that one failed.
        cat > "$TRADER_CRON" <<LINES
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
45 11,22 * * * root CEREBRO_STATE=$STATE CEREBRO_ENV=$ENV_FILE NOTICIAS_VENV=$VENV bash $APEX_DIR/scripts/cerebro.sh pensar 2>&1 | logger -t apex-cerebro
LINES
        chmod 644 "$TRADER_CRON"
        echo "Listo. Decide una vez por cierre: a las 19:45 de Buenos Aires o, si no pudo, a las 8:45."
        ;;
    pensar) trader pensar ;;
    ia-apagar)
        trader apagar
        rm -f "$TRADER_CRON"
        ;;
    empresas)
        [ -f "$CRON" ] || die "primero: sudo bash scripts/cerebro.sh instalar"
        install_sdk
        ensure_key trader clave
        grep -q '^SEC_CONTACTO=.*@' "$ENV_FILE" || ask_contact
        chooser contacto || die "si el mail está mal escrito, borrá SEC_CONTACTO de $ENV_FILE y probá de nuevo"
        chooser prender
        # It only works when there are new reports: four times a year.
        cat > "$COMPANIES_CRON" <<LINES
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
55 11,22 * * * root CEREBRO_STATE=$STATE CEREBRO_ENV=$ENV_FILE NOTICIAS_VENV=$VENV bash $APEX_DIR/scripts/cerebro.sh elegir 2>&1 | logger -t apex-cerebro
LINES
        chmod 644 "$COMPANIES_CRON"
        echo "Listo. Elige a las 19:55 de Buenos Aires o, si no pudo, a las 8:55. Compra al próximo cierre."
        ;;
    elegir) chooser elegir ;;
    empresas-apagar)
        chooser apagar
        rm -f "$COMPANIES_CRON"
        ;;
    correr | operar | estado | detalle | rearmar) cerebro "$1" ;;
    riesgo | aporte) cerebro "$@" ;;
    quitar)
        rm -f "$CRON" "$PRACTICE_CRON" "$TRADER_CRON" "$COMPANIES_CRON"
        echo "Apagado. La historia queda en $STATE."
        ;;
    *) die "uso: sudo bash scripts/cerebro.sh instalar|practica|ia|ia-apagar|empresas|empresas-apagar|estado|detalle|rearmar|riesgo|aporte|quitar" ;;
esac
