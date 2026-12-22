#!/usr/bin/env bash
# Download two years of stock prices from the server, beside the running bot.
#
#   bash scripts/bajar_precios_alpaca.sh
#
# Leaves ~/apex-precios.tar. It uses the image and the Alpaca keys the bot
# already has, in a separate container that is removed at the end. It doesn't
# touch the bot's folder, database or Redis.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
BOT_ENV="${APEX_BOT_ENV:-/opt/apex-trading/.env}"
IMAGE="${APEX_IMAGE:-apex-trading:latest}"
OUT="$HOME/apex-precios"

die() { echo "ERROR: $*" >&2; exit 1; }

sudo docker image inspect "$IMAGE" >/dev/null 2>&1 || die "no encuentro la imagen $IMAGE del bot"
keys="$(mktemp)"
trap 'rm -f "$keys"' EXIT
sudo grep -E '^ALPACA_API_(KEY|SECRET)=' "$BOT_ENV" | tr -d '\r' > "$keys" ||
    die "no encuentro las claves de Alpaca en $BOT_ENV"

mkdir -p "$OUT"
# The oom score makes this the first to go if memory runs out, not the bot.
sudo docker run --rm --name apex-precios --no-healthcheck \
    --memory 128m --cpus 0.5 --oom-score-adj 1000 --user "$(id -u):$(id -g)" \
    --env-file "$keys" -v "$REPO/scripts:/scripts:ro" -v "$OUT:/out" \
    --entrypoint python "$IMAGE" /scripts/download_alpaca_bars.py \
    --symbols AAPL MSFT SPY NVDA TTWO QQQ --start 2025-01-01 --end 2026-12-01 --out /out

tar -C "$OUT" -cf "$HOME/apex-precios.tar" .
echo "Listo: $(du -h "$HOME/apex-precios.tar" | cut -f1) en ~/apex-precios.tar"
