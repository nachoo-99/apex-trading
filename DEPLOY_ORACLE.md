# APEX TRADING — Deploy en Oracle Cloud Always Free

Guía paso a paso para correr APEX 24/7 **gratis, para siempre**, en la tier
"Always Free" de Oracle Cloud (Ampere A1, 4 OCPU / 24 GB RAM, arm64).

> **Por qué Oracle Always Free:** Oracle ofrece hasta 4 OCPU Ampere A1 + 24 GB
> RAM + 200 GB de block storage **sin caducidad**, siempre que la cuenta siga
> en Free Tier. Es la única nube seria con una máquina arm64 de 24 GB gratuita
> indefinidamente. APEX fue dockerizado multi-arch (arm64 + amd64) exactamente
> por eso.

---

## 0. Pre-requisitos

- Cuenta en Oracle Cloud (la creación pide tarjeta de crédito como verificación
  pero no cobra si te quedás en Free Tier).
- Keys de Alpaca **paper** (`https://alpaca.markets` → Paper Trading → Generate).
- Una tu fork del repo en GitHub (para que `cloud-init` pueda clonarlo).
- Opcional pero recomendado: bot de Telegram (`@BotFather`) + chat ID
  (`@userinfobot`) para alertas.

---

## 1. Crear la VM Ampere A1

En Oracle Cloud Console → **Compute → Instances → Create Instance**:

| Campo                | Valor                                                      |
|----------------------|------------------------------------------------------------|
| Name                 | `apex-trading`                                             |
| Image                | Canonical Ubuntu 22.04 (arm64)                             |
| Shape                | `VM.Standard.A1.Flex`  **(Always Free eligible)**          |
| OCPU                 | 4                                                          |
| Memory (GB)          | 24                                                         |
| VNIC                 | dejar la default                                           |
| Public IP            | **Assign public IPv4 address**                             |
| SSH keys             | pegá tu clave pública                                      |
| Boot volume size     | 100 GB (tier gratuito llega a 200)                         |
| Advanced → Initialization script | pegá el contenido de `infra/cloud-init.yaml` |

> **Importante:** antes de pegar `cloud-init.yaml`, editá la línea
> `git clone https://github.com/YOUR_USER/apex-trading.git` y reemplazá
> `YOUR_USER` por tu usuario real de GitHub.

Apretá **Create**. La VM tarda ~2 min en aprovisionarse y ~5 min más en terminar
el cloud-init (instala Docker, clona el repo, prepara `.env`, instala el
systemd unit).

---

## 2. Abrir puertos en la Security List

La VM tiene firewall propio (`ufw`, ya configurado por cloud-init), pero Oracle
tiene un firewall superior a nivel de subred.

En la consola → **Networking → Virtual Cloud Networks → vcn-… → Security Lists
→ Default Security List** → **Add Ingress Rules**:

| Source CIDR | Protocol | Dest Port | Descripción                          |
|-------------|----------|-----------|--------------------------------------|
| `0.0.0.0/0` | TCP      | `22`      | SSH (normalmente ya abierto)         |
| `0.0.0.0/0` | TCP      | `443`     | Dashboard vía Caddy (TLS + basic auth) |
| `0.0.0.0/0` | TCP      | `9443`    | Prometheus vía Caddy (TLS + basic auth) |

> **Nada más se expone.** El dashboard FastAPI (8000), Grafana (3000),
> Postgres (5432), Redis (6379) y Prometheus (9090) quedan bindeados a
> loopback dentro de la VM. El único camino desde internet es el reverse
> proxy Caddy con TLS + basic auth, y el dashboard además exige el bearer
> token `APEX_DASHBOARD_TOKEN`.

> **Seguridad:** si querés que solo tu IP acceda, reemplazá `0.0.0.0/0` por
> `TU.IP.PUBLICA/32` en las reglas de 443/9443. Podés averiguarla en
> `https://ifconfig.me`.

---

## 3. Primer login + configurar secretos

```bash
ssh ubuntu@<PUBLIC_IP>
cd /opt/apex-trading
sudo nano .env
```

Llená como mínimo:

```env
APP_ENV=prod
JSON_LOGS=1

# MODO PAPER 24/7 — NO CAMBIAR hasta completar GO_LIVE_CHECKLIST.md.
# DRY_RUN=1: las órdenes se simulan en memoria, jamás salen del proceso.
# /status tiene que devolver connector: "dry_run".
DRY_RUN=1
# Datos de mercado REALES (quotes + barras) desde la data API de Alpaca,
# con fills simulados al precio real de mercado:
DRY_RUN_DATA_SOURCE=alpaca

# Keys PAPER de Alpaca (solo se usan para datos de mercado en este modo):
ALPACA_API_KEY=PKXXXXXXXXXXXXXXXXXX
ALPACA_API_SECRET=SSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSS
ALPACA_PAPER=true

POSTGRES_PASSWORD=<generá uno fuerte con `openssl rand -base64 24`>
GRAFANA_PASSWORD=<generá uno fuerte con `openssl rand -base64 24`>

APEX_DASHBOARD_TOKEN=<generá uno con `openssl rand -hex 32`>
# El bind queda en loopback — Caddy es quien publica 443:
APEX_DASHBOARD_BIND=127.0.0.1:8000

# Basic auth del reverse proxy (capa extra sobre el bearer token).
# Hash: docker run --rm caddy:2-alpine caddy hash-password --plaintext 'TU_PASSWORD'
# OJO: escapá cada `$` del hash como `$$` (interpolación de docker compose).
CADDY_BASIC_AUTH_USER=apex
CADDY_BASIC_AUTH_HASH=$$2a$$14$$...

TELEGRAM_BOT_TOKEN=123456:AAE...
TELEGRAM_CHAT_ID=98765432
```

### 3 bis. Acceso al dashboard desde internet

Ya viene resuelto por el servicio `caddy` del compose: TLS (certificado
interno autofirmado — el browser avisa una vez) + basic auth en `:443`, y
el FastAPI exige además `Authorization: Bearer <APEX_DASHBOARD_TOKEN>`.
Si tenés un dominio apuntando a la VM, editá `infra/caddy/Caddyfile`
(reemplazá `:443` por tu dominio y borrá `tls internal`) para certificados
automáticos de Let's Encrypt.

Permisos estrictos:
```bash
sudo chown ubuntu:ubuntu .env
sudo chmod 600 .env
```

---

## 4. Levantar el stack y habilitar auto-start

```bash
sudo systemctl enable --now apex-trading
```

Esto construye la imagen (la primera vez tarda 5-10 min en arm64 porque compila
algunas wheels) y levanta los 6 containers: `apex-redis`, `apex-timescaledb`,
`apex-trader`, `apex-prometheus`, `apex-grafana`, `apex-caddy`.

Verificación rápida (el `connector: "dry_run"` es el gate crítico del modo paper):
```bash
docker compose ps                          # todos Up (healthy)
curl -s http://localhost:8000/health
curl -s -H "Authorization: Bearer $APEX_DASHBOARD_TOKEN" \
    http://localhost:8000/status | jq .connector    # → "dry_run"
```

Capturá la evidencia del boot:
```bash
mkdir -p evidence
docker compose ps > evidence/deploy_boot.txt
docker logs apex-trader 2>&1 | head -100 >> evidence/deploy_boot.txt
curl -s -H "Authorization: Bearer $APEX_DASHBOARD_TOKEN" \
    http://localhost:8000/status >> evidence/deploy_boot.txt
```

Los logs:
```bash
sudo journalctl -u apex-trading -f             # systemd wrapper
docker logs -f apex-trader                     # bot
docker compose logs -f --tail=200              # todos
```

---

## 5. Acceso al dashboard

- **Dashboard (FastAPI + WS):** `https://<PUBLIC_IP>/` con la basic auth de
  Caddy (que tras validar inyecta el bearer token hacia el FastAPI):
  ```bash
  curl -k -u apex:TU_PASSWORD https://<PUBLIC_IP>/status | jq
  ```
  (`-k` por el certificado autofirmado; con dominio + Let's Encrypt no hace
  falta. El WebSocket `/ws` sigue pidiendo `?token=<APEX_DASHBOARD_TOKEN>`.)
  Importante: en `.env` seteá `APEX_DOMAIN=<PUBLIC_IP>` — es el subject del
  certificado TLS.
- **Prometheus:** `https://<PUBLIC_IP>:9443/` (misma basic auth).
- **Grafana (Phase 4):** loopback only — SSH tunnel:
  `ssh -L 3000:127.0.0.1:3000 ubuntu@<PUBLIC_IP>` → `http://localhost:3000`.
- El SSH tunnel clásico al dashboard sigue funcionando:
  `ssh -L 8000:127.0.0.1:8000 ubuntu@<PUBLIC_IP>`.

Cambiá la password de Grafana en el primer login.

---

## 6. Verificar que todo corre

Sanity checklist:

1. `docker compose ps` muestra los 5 containers en estado `Up (healthy)`.
2. `curl http://localhost:8000/health` devuelve `{"status":"ok"}`.
3. `curl http://localhost:9091/metrics` devuelve métricas Prometheus.
4. `docker logs apex-trader | grep "Connected to Alpaca"` tiene que aparecer.
5. `docker logs apex-trader | grep "Reconciler"` sincronizó posiciones.
6. Grafana levanta la fuente de datos Prometheus provisionada automáticamente.
7. Si configuraste Telegram, te llega un mensaje de boot con el banner.

---

## 7. Operaciones de día a día

**Reiniciar el stack (actualización):**
```bash
cd /opt/apex-trading
git pull
sudo systemctl restart apex-trading
```
El unit file re-buildea la imagen si el `Dockerfile` o el código cambiaron.

**Parar solo el trader dejando infra viva:**
```bash
docker compose stop apex-trader
```

**Kill switch de emergencia** (el trader arranca pero rehúsa operar):
```bash
sudo nano .env   # KILL_SWITCH=1
sudo systemctl restart apex-trading
```

**Resetear el risk breaker después de un disparo:**
```bash
curl -X POST http://127.0.0.1:8000/breaker/reset \
  -H "Authorization: Bearer $APEX_DASHBOARD_TOKEN" \
  -H "Content-Type: application/json" -d '{"operator":"tu-nombre"}'
```
Con el freno disparado por pérdidas seguidas o por drawdown el bot no abre
posiciones nuevas, pero sigue cerrando las que tiene. El reset también pone en
cero la racha de pérdidas y los cooldowns.

**Rotar logs:** Docker ya está configurado (25 MB × 5 files por container en
`cloud-init.yaml`). Para purgar manualmente:
```bash
docker compose down
sudo docker system prune -f
sudo systemctl start apex-trading
```

---

## 8. Backups (automáticos)

TimescaleDB persiste en el volume `timescale_data`. El cloud-init instala un
cron diario (04:15 UTC) que corre `scripts/backup_timescale.sh`: dump en
formato custom (`pg_dump -Fc`) a `/opt/apex-trading/backups/` con retención
de 14 días.

Verificar que el backup funciona y es restorable (restore en seco a una DB
descartable, no toca datos vivos):

```bash
./scripts/backup_timescale.sh
./scripts/restore_check.sh          # usa el dump más reciente
tail /opt/apex-trading/backups/backup.log
```

Opcional: subir los dumps a Oracle Object Storage (free hasta 20 GB) para
tener una copia fuera de la VM.

---

## 9. Costo

**Zero USD/mes** mientras:
- Te quedes dentro de Always Free (1 VM A1 con ≤4 OCPU / ≤24 GB RAM).
- No superes 10 TB de egress/mes (APEX apenas usa ~1 GB con scraping normal).
- No uses Alpaca live — el paper endpoint es gratis.

El único riesgo de costo involuntario es pasarte de Always Free límites: Oracle
te manda email antes de empezar a cobrar. Revisá mensualmente la pestaña
**Governance → Limits, Quotas, and Usage**.

---

## 10. Problemas frecuentes

| Síntoma                                      | Causa probable                   | Fix                                        |
|----------------------------------------------|----------------------------------|--------------------------------------------|
| `docker compose up` falla con "no matching manifest for linux/arm64" | Imagen no multi-arch   | ya resuelto — nuestro Dockerfile es multi-arch, ejecutalo en la VM arm64 directamente |
| `apex-trader` en restart loop                | `.env` mal o Alpaca rechaza keys | `docker logs apex-trader` y revisá las keys |
| Dashboard no responde desde internet         | Security List no abrió 8000      | Agregá la ingress rule (paso 2)            |
| Grafana muestra "No data"                    | Prometheus no alcanza al trader  | `docker exec apex-prometheus wget -qO- http://apex-trader:9091/metrics` |
| `pip wheel` tarda una eternidad              | arm64 compila algunas libs       | es normal la primera vez (5–10 min). Después queda cacheado. |

---

## 11. Seguridad mínima

1. Deshabilitá password login SSH — solo llave pública (`/etc/ssh/sshd_config`
   → `PasswordAuthentication no` → `sudo systemctl reload ssh`).
2. Password fuerte para `POSTGRES_PASSWORD` y `GRAFANA_PASSWORD`.
3. Nunca committear `.env`. Ya está en `.gitignore`.
4. Rotar las Alpaca keys cada ~90 días.
5. Mantener el paper trading hasta tener >500 trades cerrados y un Sharpe
   comprobado — el meta-learner empieza neutral y tarda en filtrar señales.

---

## 12. Ir a live

Cuando quieras ejecutar con plata real:
1. Generá las keys live de Alpaca en su dashboard.
2. Cambiá en `.env`: `ALPACA_PAPER=false`.
3. **Dejá `DRY_RUN=1` por al menos 48 hs en paralelo** para ver señales sin
   ejecutar — `/positions` queda vacío pero `/signals` se llena.
4. Cuando estés conforme, `DRY_RUN=0` y `sudo systemctl restart apex-trading`.
5. Monitoreá el dashboard y Telegram las primeras 24 hs.

El breaker de riesgo está armado por defecto y un drawdown del 20 % peak-to-
trough lo dispara automáticamente. Un humano debe re-armarlo.
