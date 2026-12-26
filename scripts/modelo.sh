# Sourced by cerebro.sh and noticias.sh: what it takes to ask Claude for something.
# Needs VENV, ENV_FILE and die().
SDK="anthropic==2.25.0"
KEY=CEREBRO_ANTHROPIC_API_KEY

install_sdk() {
    if ! "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
        if ! python3 -m venv "$VENV" >/dev/null 2>&1; then
            apt-get update -qq
            apt-get install -y -qq python3-venv >/dev/null
            python3 -m venv --clear "$VENV"
        fi
    fi
    "$VENV/bin/python" -m pip install -q --no-cache-dir "$SDK"
}

ask_key() {
    local key tmp
    read -r -s -p "Clave de Anthropic (no se ve al pegarla): " key </dev/tty
    echo
    [ -n "$key" ] || die "hace falta la clave"
    tmp="$(mktemp "$ENV_FILE.XXXXXX")"
    grep -v "^$KEY=" "$ENV_FILE" > "$tmp" || true
    printf '%s=%s\n' "$KEY" "$key" >> "$tmp"
    mv "$tmp" "$ENV_FILE"
}

# ensure_key COMMAND...: asks until the command that tries the key says it works.
ensure_key() {
    grep -q "^$KEY=." "$ENV_FILE" || ask_key
    until "$@"; do ask_key; done
}
