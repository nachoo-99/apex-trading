# APEX TRADING — Docker Runbook

**Fecha de primer deploy exitoso:** 2026-05-30  
**Autor:** Franco Nicolas Vidal  
**Rama:** `audit-quick-wins`

---

## Estado del sistema al cierre de sesión

| Servicio | Imagen | Puerto (host) | Estado |
|---|---|---|---|
| `apex-trader` | `apex-trading:latest` | `127.0.0.1:8000` (dashboard), `127.0.0.1:9091` (metrics) | ✅ healthy |
| `apex-redis` | `redis:7.2-alpine` | `127.0.0.1:6379` | ✅ healthy |
| `apex-timescaledb` | `timescale/timescaledb:latest-pg16` | `127.0.0.1:5432` | ✅ healthy |
| `apex-prometheus` | `prom/prometheus:latest` | `127.0.0.1:9090` | ✅ healthy |
| `apex-grafana` | `grafana/grafana:latest` | `127.0.0.1:3000` (loopback, Phase 4) | ✅ healthy |
| `apex-caddy` | `caddy:2-alpine` | `0.0.0.0:443` (dashboard), `0.0.0.0:9443` (Prometheus) — únicos puertos públicos, TLS + basic auth | ✅ healthy |

> **Desde 11/6/2026 el stack corre con `DRY_RUN=1` + `DRY_RUN_DATA_SOURCE=alpaca`:**
> connector simulado en memoria (`/status` → `connector: "dry_run"`), datos de
> mercado REALES vía la data API de Alpaca. Ninguna orden sale del proceso.
> Ver `DEPLOY_ORACLE.md` y `GO_LIVE_CHECKLIST.md`.

**Cuenta Alpaca Paper (PA3K4HO2TZ5D):** equity $99,998.77 · cash $99,890 · buying_power $199,888.77  
**Circuit breaker:** ARMED  
**Estrategia activa:** mean_reversion (esperando datos de mercado, aprendizaje en 6 h)

---

## Comandos de operación diaria

```bash
# Levantar todo (idempotente)
docker compose up -d

# Ver estado de contenedores
docker compose ps

# Ver logs del bot en tiempo real
docker compose logs apex-trader -f

# Parar todo (conserva volúmenes — datos intactos)
docker compose stop

# Parar y destruir TODO (incluyendo datos de BD y Redis)
docker compose down -v   # ¡IRREVERSIBLE!
```

---

## Dashboard API

Base URL: `http://127.0.0.1:8000`  
Auth: `Authorization: Bearer <APEX_DASHBOARD_TOKEN>` (leer del `.env`)

| Método | Endpoint | Auth | Descripción |
|---|---|---|---|
| GET | `/health` | No | Health check para orchestradores |
| GET | `/status` | Sí | Estado completo del bot |
| GET | `/positions` | Sí | Posiciones abiertas |
| GET | `/orders` | Sí | Últimas 50 órdenes |
| GET | `/signals` | Sí | Últimas 50 señales |
| GET | `/news` | Sí | Últimas 20 noticias con sentiment VADER |
| GET | `/metrics` | Sí | Prometheus text format |
| POST | `/breaker/reset` | Sí | Re-arma el circuit breaker manualmente |
| WS | `/ws?token=<tok>` | Token en QS | WebSocket de eventos en tiempo real |

### Ejemplo: verificar estado

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/status \
  -H "Authorization: Bearer $(grep APEX_DASHBOARD_TOKEN .env | cut -d= -f2)"
```

### Ejemplo: resetear circuit breaker

```bash
curl -X POST http://127.0.0.1:8000/breaker/reset \
  -H "Authorization: Bearer $(grep APEX_DASHBOARD_TOKEN .env | cut -d= -f2)" \
  -H "Content-Type: application/json" \
  -d '{"operator":"tu-nombre"}'
```

---

## Circuit breaker — cuándo y por qué tripea

El circuit breaker es la última línea de defensa de riesgo. Detiene órdenes pero el bot sigue corriendo.

| Causa de trip | Descripción | Acción |
|---|---|---|
| `reconciler_drift` | Posición en el broker no está en la BD local (o viceversa) | Verificar la posición, cerrarla si es un residuo, luego `/breaker/reset` |
| `drawdown` | Drawdown de equity superó el 20% | Revisar posiciones y pérdidas antes de resetear |
| `consecutive_losses` | 4 pérdidas consecutivas | Revisar estrategia |
| `kill_switch` | `KILL_SWITCH=1` en `.env` | Cambiar env var y reiniciar |
| `panic` | Error interno crítico | Ver logs, investigar antes de resetear |

**Escenario frecuente en arranque limpio:** TimescaleDB vacía + posición existente en Alpaca = drift. Resolución:
1. Revisar qué posición está solo en el broker: ver `only_broker` en los logs del reconciliador
2. Opcionalmente cerrarla manualmente si es un residuo de pruebas
3. `POST /breaker/reset` con tu nombre como operador

---

## Fixes aplicados en esta sesión (2026-05-30)

### Problemas encontrados y resueltos

| # | Problema | Solución |
|---|---|---|
| 1 | `APEX_DASHBOARD_HOST=127.0.0.1` en `.env` → FastAPI escuchaba en loopback del container → el port mapping de Docker no llegaba | Cambiado a `0.0.0.0`. El compose expone solo `127.0.0.1:8000` en el host, así que es seguro. |
| 2 | `APEX_DASHBOARD_TOKEN` vacío con host no-loopback → warning de seguridad | Token generado (64 hex chars) y guardado en `.env` |
| 3 | `Dockerfile` listaba `README.md` en `COPY` pero el archivo no existía y estaba en `.dockerignore` | Removido `README.md` del `COPY` (no es necesario para `pip wheel` de deps externas) |
| 4 | `Dockerfile` usaba Python 3.11 vs 3.12 local → inconsistencia | Actualizado a Python 3.12 |
| 5 | `vaderSentiment` y `python-telegram-bot` no estaban en el `pip wheel` del Dockerfile | Agregados |
| 6 | Sin `.dockerignore` → `COPY . /app` metía `.env` con API keys dentro de la imagen | Creado `.dockerignore` excluyendo `.env`, `__pycache__`, `.git`, `logs/`, etc. |
| 7 | `event.detail` typo en `main.py:294` → `AttributeError` en cada trip del circuit breaker | Corregido a `event.message` |
| 8 | Sin endpoint para resetear el circuit breaker desde la API → requería restart del container | Agregado `POST /breaker/reset` en `api/app.py` |

### Lo que quedó pendiente (bugs menores, no bloqueantes)

| Bug | Síntoma en logs | Impacto |
|---|---|---|
| `news.feed.publish_failed: no codec for kind='news'` | Se loguea en cada ciclo de news | Noticias no fluyen por el bus Redis a otros consumers, pero sí aparecen en `/news` y `/status` |
| Yahoo Finance 429 / Reuters 404 | `news.feed.fetch_failed` | Solo MarketWatch funciona como fuente de noticias |

---

## Arquitectura del stack Docker

```
Host Windows 11
│
├── 127.0.0.1:8000  ──► apex-trader:8000  (FastAPI dashboard, Bearer auth)
├── 127.0.0.1:9091  ──► apex-trader:9091  (Prometheus metrics)
├── 127.0.0.1:9090  ──► apex-prometheus:9090
├── 127.0.0.1:6379  ──► apex-redis:6379
├── 127.0.0.1:5432  ──► apex-timescaledb:5432
└── 0.0.0.0:3000    ──► apex-grafana:3000  (Grafana, credenciales en .env)

Red interna Docker: apex (bridge)
  apex-trader  ──► redis://redis:6379/0
  apex-trader  ──► postgresql://apex@timescaledb:5432/apex
  prometheus   ──► http://apex-trader:9091 (scrape)
  grafana      ──► http://prometheus:9090
  grafana      ──► postgresql://apex@timescaledb:5432/apex
```

---

## Rebuild completo (si cambia código)

```bash
# Solo trader (más común)
docker compose build apex-trader
docker compose up -d --no-deps apex-trader

# Stack completo desde cero
docker compose build
docker compose up -d
```

---

## Acceso a Grafana

URL: `http://localhost:3000`  
Usuario y contraseña: definidos en `.env` como `GRAFANA_USER` / `GRAFANA_PASSWORD`

Los datasources (Prometheus y TimescaleDB) están provisionados automáticamente desde `infra/grafana/provisioning/`.
