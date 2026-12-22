#!/usr/bin/env bash
# Install APEX on any Ubuntu/Debian machine (Azure VM, another host, WSL).
#
#   sudo bash install.sh             new installation
#   sudo bash install.sh --restore   bring everything back from the backups
#
# Safe to run again: it keeps the existing .env and database.
# shellcheck disable=SC1091,SC2154  # os-release; variables set by ask()
set -euo pipefail

REPO_URL="${APEX_REPO:-https://github.com/nachoo-99/apex-trading.git}"
REF="${APEX_REF:-main}"
export APEX_DIR="${APEX_DIR:-/opt/apex-trading}"
export BACKUP_ENV="${BACKUP_ENV:-/etc/apex-backup.env}"

MODE=new
case "${1:-}" in
    "") ;;
    --restore) MODE=restore ;;
    *) echo "Uso: sudo bash install.sh [--restore]" >&2; exit 2 ;;
esac

say() { printf '\n==> %s\n' "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

# ask VAR "question" [secret]
# A secret is visible while it is pasted, so it can be checked. Enter then
# replaces it with its two ends, so it isn't left in screenshots.
ask() {
    local answer cols rows shown
    read -r -p "$2: " answer </dev/tty
    if [ "${3:-}" = secret ] && [ -n "$answer" ]; then
        shown="${#answer} caracteres"
        [ "${#answer}" -lt 16 ] || shown="${answer:0:3}...${answer: -3}, $shown"
        cols="$(stty size </dev/tty 2>/dev/null | cut -d' ' -f2)"
        [ "${cols:-0}" -gt 0 ] || cols=80
        rows=$(((${#2} + 2 + ${#answer} - 1) / cols + 1))
        printf '\033[%dA\033[J%s: [%s]\n' "$rows" "$2" "$shown" >/dev/tty
    fi
    printf -v "$1" '%s' "$answer"
}

set_env() { # set_env KEY VALUE: replace or add a line in .env
    local tmp
    tmp="$(mktemp "$APEX_DIR/.env.XXXXXX")"
    grep -v "^$1=" "$APEX_DIR/.env" > "$tmp" || true
    printf '%s=%s\n' "$1" "$2" >> "$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$APEX_DIR/.env"
}

env_value() { grep "^$1=" "$APEX_DIR/.env" | tail -1 | cut -d= -f2- | tr -d '\r'; }

# The bot starts even with rejected keys, only without prices: check them here.
check_alpaca() {
    local code
    while true; do
        # The keys go on stdin so they don't show up in the process list.
        code="$(printf 'header = "APCA-API-KEY-ID: %s"\nheader = "APCA-API-SECRET-KEY: %s"\n' \
            "$(env_value ALPACA_API_KEY)" "$(env_value ALPACA_API_SECRET)" |
            curl -s -m 20 -o /dev/null -w '%{http_code}' -K - \
                "${ALPACA_CHECK_URL:-https://paper-api.alpaca.markets/v2/account}" || true)"
        case "$code" in
            200) echo "Alpaca aceptó las claves."; return ;;
            401 | 403) echo "Alpaca rechazó las claves. Tienen que ser las de Paper Trading." ;;
            *) echo "No pude comprobar las claves de Alpaca (respuesta: $code). Sigo igual."; return ;;
        esac
        ask alpaca_key "API key de Alpaca PAPER (Enter para seguir con precios inventados)"
        if [ -z "$alpaca_key" ]; then
            set_env ALPACA_API_KEY ""
            set_env ALPACA_API_SECRET ""
            return
        fi
        ask alpaca_secret "API secret de Alpaca" secret
        set_env ALPACA_API_KEY "$alpaca_key"
        set_env ALPACA_API_SECRET "$alpaca_secret"
    done
}

[ "$(id -u)" -eq 0 ] || die "correlo con sudo"
. /etc/os-release
case "$ID" in ubuntu | debian) ;; *) die "solo Ubuntu o Debian (esto es $ID)" ;; esac

# --- System -----------------------------------------------------------------
say "Programas necesarios"
export DEBIAN_FRONTEND=noninteractive
# A new cloud VM is still running its own first-boot updates: wait for them.
if command -v cloud-init >/dev/null; then cloud-init status --wait >/dev/null 2>&1 || true; fi
echo 'DPkg::Lock::Timeout "600";' > /etc/apt/apt.conf.d/90apex-lock-timeout
for _ in $(seq 30); do
    apt-get update -qq && break
    sleep 10
done
apt-get install -y -qq ca-certificates curl git jq openssl restic cron >/dev/null

if ! docker compose version >/dev/null 2>&1; then
    say "Docker"
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$ID $VERSION_CODENAME stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update -qq
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io \
        docker-buildx-plugin docker-compose-plugin >/dev/null
    if [ ! -f /etc/docker/daemon.json ]; then
        echo '{"log-driver":"json-file","log-opts":{"max-size":"10m","max-file":"3"}}' \
            > /etc/docker/daemon.json
        systemctl restart docker
    fi
    systemctl enable docker >/dev/null 2>&1 || true
fi

mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$mem_mb" -lt 3000 ] && [ "$(wc -l < /proc/swaps)" -le 1 ]; then
    say "Memoria de intercambio de 4 GB (la máquina tiene $mem_mb MB)"
    fallocate -l 4G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# --- Code -------------------------------------------------------------------
if [ ! -d "$APEX_DIR/.git" ]; then
    say "Código ($REF)"
    git clone -q --branch "$REF" "$REPO_URL" "$APEX_DIR"
fi
cd "$APEX_DIR"

# --- Backup destination -----------------------------------------------------
if [ ! -f "$BACKUP_ENV" ]; then
    say "Backups cifrados fuera de esta máquina (ver MUDANZA.md)"
    [ "$MODE" = restore ] || echo "Si todavía no tenés la cuenta, apretá Enter y sumalos después."
    ask endpoint "Endpoint (con Tigris: t3.storage.dev)"
fi
if [ ! -f "$BACKUP_ENV" ] && { [ -n "$endpoint" ] || [ "$MODE" = restore ]; }; then
    endpoint="${endpoint#https://}"
    endpoint="${endpoint%/}"
    while true; do
        ask bucket "Nombre del bucket"
        # S3 only takes lower-case names; Backblaze's website allows others.
        [[ "$bucket" =~ [^a-z0-9-] ]] || break
        echo "Ese nombre no sirve: solo minúsculas, números y guiones. Creá otro bucket."
    done
    while true; do
        ask key_id "Access Key ID (en Backblaze: keyID)"
        # Backblaze's master key ID has 12 characters and S3 doesn't accept it.
        [[ "$endpoint" == *backblazeb2.com && ${#key_id} -eq 12 ]] || break
        echo "Esa es la clave maestra de Backblaze, que no sirve para esto."
        echo "En Application Keys, usá 'Add a New Application Key' y pegá el keyID nuevo."
    done
    ask app_key "Secret Access Key (en Backblaze: applicationKey)" secret
    [ -n "$endpoint" ] && [ -n "$bucket" ] && [ -n "$key_id" ] && [ -n "$app_key" ] || die "faltan datos del backup"
    if [ "$MODE" = restore ]; then
        ask password "Contraseña de los backups" secret
        [ -n "$password" ] || die "sin esa contraseña no se pueden abrir los backups"
    else
        password="$(openssl rand -hex 24)"
        new_password=1
    fi
    (
        umask 077
        # %q quotes the values: this file is read back by bash.
        {
            printf 'export RESTIC_REPOSITORY=%q\n' "s3:https://$endpoint/$bucket/apex"
            printf 'export RESTIC_PASSWORD=%q\n' "$password"
            printf 'export AWS_ACCESS_KEY_ID=%q\n' "$key_id"
            printf 'export AWS_SECRET_ACCESS_KEY=%q\n' "$app_key"
            # Tigris rejects path-style URLs, so put the bucket in the host.
            # Living here, it also covers restic commands typed by hand.
            echo 'restic() { command restic -o s3.bucket-lookup=dns "$@"; }'
            case "$endpoint" in
                *storage.dev | *r2.cloudflarestorage.com) echo 'export AWS_DEFAULT_REGION=auto' ;;
                s3.*.backblazeb2.com)
                    region="${endpoint#s3.}"
                    printf 'export AWS_DEFAULT_REGION=%q\n' "${region%.backblazeb2.com}"
                    ;;
            esac
        } > "$BACKUP_ENV"
    )
fi
# shellcheck disable=SC1090
[ ! -f "$BACKUP_ENV" ] || . "$BACKUP_ENV"
if [ ! -f "$BACKUP_ENV" ]; then
    echo "Sin backups por ahora."
elif [ "$MODE" = restore ]; then
    restic snapshots --host apex >/dev/null || {
        rm -f "$BACKUP_ENV"
        die "no pude abrir los backups: revisá los cinco datos"
    }
elif ! restic cat config >/dev/null 2>&1; then
    restic init || {
        rm -f "$BACKUP_ENV"
        die "no pude crear el depósito de backups: revisá endpoint, bucket y claves. Con Backblaze, la clave necesita lectura y escritura, y 'Allow List All Bucket Names' tildado"
    }
fi
# Only now is the password worth saving: the repository exists.
if [ -n "${new_password:-}" ]; then
    cat <<MSG

  El depósito de backups quedó creado.

  CONTRASEÑA DE LOS BACKUPS:  $password

  Guardala ahora en tu gestor de contraseñas, junto con el endpoint, el
  bucket, el Access Key ID y el Secret Access Key. Sin ella nadie puede abrir
  los backups, vos tampoco. No la mandes en capturas ni la pegues en un chat.

MSG
    ok=""
    while [ "$ok" != GUARDADA ]; do ask ok "Escribí GUARDADA para seguir"; done
fi

# --- Settings and data ------------------------------------------------------
if [ "$MODE" = restore ]; then
    say "Restaurar"
    bash scripts/restore.sh
elif [ ! -f .env ]; then
    say "Configuración (simulación, sin plata real)"
    install -m 600 .env.example .env
    set_env DRY_RUN 1
    set_env POSTGRES_PASSWORD "$(openssl rand -hex 24)"
    set_env APEX_DASHBOARD_TOKEN "$(openssl rand -hex 32)"
    ask alpaca_key "API key de Alpaca PAPER"
    ask alpaca_secret "API secret de Alpaca" secret
    set_env ALPACA_API_KEY "$alpaca_key"
    set_env ALPACA_API_SECRET "$alpaca_secret"
    ask tg_token "Token del bot de Telegram (Enter para omitir)" secret
    if [ -n "$tg_token" ]; then
        ask tg_chat "Chat ID de Telegram"
        set_env TELEGRAM_BOT_TOKEN "$tg_token"
        set_env TELEGRAM_CHAT_ID "$tg_chat"
    fi
fi

if [ -n "$(env_value ALPACA_API_KEY)" ]; then check_alpaca; fi

say "Construir y arrancar (la primera vez tarda varios minutos)"
docker compose -f docker-compose.slim.yml up -d --build

chmod +x scripts/backup_offsite.sh scripts/restore.sh
if [ -f "$BACKUP_ENV" ]; then
    say "Backup automático cada 2 horas"
    cat > /etc/cron.d/apex-offsite-backup <<CRON
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
17 */2 * * * root APEX_DIR=$APEX_DIR BACKUP_ENV=$BACKUP_ENV $APEX_DIR/scripts/backup_offsite.sh 2>&1 | logger -t apex-backup
CRON
    chmod 644 /etc/cron.d/apex-offsite-backup
fi

say "Comprobación"
for _ in $(seq 60); do
    curl -fs http://127.0.0.1:8000/health >/dev/null 2>&1 && break
    sleep 5
done
token="$(grep '^APEX_DASHBOARD_TOKEN=' .env | cut -d= -f2-)"
connector="$(curl -fs -H "Authorization: Bearer $token" http://127.0.0.1:8000/status | jq -r .connector || true)"
[ -n "$connector" ] || die "el bot no respondió: mirá 'docker logs apex-trader'"
echo "Bot en marcha. Conector: $connector"
[ "$connector" = dry_run ] || echo "ATENCIÓN: no está en simulación."
if [ -f "$BACKUP_ENV" ]; then
    scripts/backup_offsite.sh
    echo "Listo."
else
    echo "Listo, pero SIN BACKUPS. Para sumarlos: sudo bash $APEX_DIR/scripts/install.sh"
fi
