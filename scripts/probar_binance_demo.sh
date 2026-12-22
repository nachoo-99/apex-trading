#!/usr/bin/env bash
# Try the Binance demo account from the server, beside the running bot.
#
#   bash scripts/probar_binance_demo.sh           asks for the keys the first time
#   bash scripts/probar_binance_demo.sh --claves  asks for them again
#
# It uses the image the bot already has, in a separate container that is removed
# at the end. It doesn't touch the bot's folder, .env, database or Redis.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
KEYS="${APEX_BINANCE_ENV:-$HOME/.apex-binance-demo.env}"
IMAGE="${APEX_IMAGE:-apex-trading:latest}"
BOT="${APEX_BOT_CONTAINER:-apex-trader}"

die() { echo "ERROR: $*" >&2; exit 1; }

# ask VAR "question": visible while it is pasted, so it can be checked. Enter
# then replaces it with its two ends, so it isn't left in screenshots.
ask() {
    local answer cols rows shown
    read -r -p "$2: " answer </dev/tty
    cols="$(stty size </dev/tty 2>/dev/null | cut -d' ' -f2)"
    [ "${cols:-0}" -gt 0 ] || cols=80
    rows=$(((${#2} + 2 + ${#answer} - 1) / cols + 1))
    answer="${answer//[[:space:]]/}"
    shown="${#answer} caracteres"
    [ "${#answer}" -lt 16 ] || shown="${answer:0:3}...${answer: -3}, $shown"
    printf '\033[%dA\033[J%s: [%s]\n' "$rows" "$2" "$shown" >/dev/tty
    printf -v "$1" '%s' "$answer"
}

ask_keys() {
    local key="" secret=""
    echo "Pegá las claves de la cuenta DEMO. Se ven mientras las pegás y se tapan al apretar Enter."
    ask key "API Key"
    ask secret "Secret Key"
    [ -n "$key" ] && [ -n "$secret" ] || die "faltó una de las dos claves"
    [ "$key" != "$secret" ] || die "pegaste dos veces la misma clave"
    (umask 077 && printf 'BINANCE_API_KEY=%s\nBINANCE_API_SECRET=%s\n' "$key" "$secret" > "$KEYS.new")
    mv "$KEYS.new" "$KEYS"
}

bot_state() {
    sudo docker inspect -f '{{.State.Running}} {{.State.StartedAt}} {{.RestartCount}}' "$BOT" 2>/dev/null || true
}

sudo docker image inspect "$IMAGE" >/dev/null 2>&1 || die "no encuentro la imagen $IMAGE del bot"
if [ ! -f "$KEYS" ] || [ "${1:-}" = --claves ]; then ask_keys; fi

before="$(bot_state)"
while true; do
    code=0
    # The oom score makes the test the first to go if memory runs out, not the bot.
    sudo docker run --rm --name apex-binance-check --no-healthcheck \
        --memory 200m --cpus 1 --oom-score-adj 1000 \
        --env-file "$KEYS" -e APEX_PROFILE=binance-demo \
        -v "$REPO:/app:ro" "$IMAGE" python scripts/check_binance_demo.py || code=$?
    [ "$code" -eq 3 ] || break
    echo
    echo "Binance rechazó las claves. Tienen que ser de la demo y, si tienen restricción de IP, incluir la de este servidor."
    ask_keys
done

if [ -n "$before" ]; then
    if [ "$(bot_state)" = "$before" ]; then
        echo "El bot de la simulación no se reinició durante la prueba."
    else
        echo "ATENCIÓN: el bot de la simulación se reinició o se detuvo durante la prueba."
    fi
fi
exit "$code"
