#!/usr/bin/env bash
# The trend strategy (TENDENCIA.md), beside the split of cerebro.sh. Simulated money only.
#
#   sudo bash scripts/tendencia.sh instalar | estado | rearmar | quitar
#
# Same runner, prices and schedule as cerebro.sh, with its own rules and history.
set -euo pipefail
export CEREBRO_RULES=tendencia
export CEREBRO_CRON="${CEREBRO_CRON:-/etc/cron.d/apex-tendencia}"
export CEREBRO_VERSUS="${CEREBRO_VERSUS:-/var/lib/apex-cerebro/estado.json}"
export CEREBRO_STATE="${CEREBRO_STATE:-/var/lib/apex-cerebro/tendencia.json}"
exec bash "$(dirname "$0")/cerebro.sh" "$@"
