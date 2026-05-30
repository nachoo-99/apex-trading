# APEX TRADING — Estado para el lunes

**Preparado:** 2026-05-30 (sábado)  
**Para operar:** lunes 2026-06-01, apertura NYSE 09:30 ET (14:30 UTC)  
**Rama activa:** `audit-quick-wins` (último commit: `46ae574`)

---

## Qué hay que hacer el lunes a la mañana

### 1. Confirmar que el stack sigue corriendo

```bash
docker compose ps
```

Todos deberían mostrar `Up` o `healthy`. Si alguno cayó:

```bash
docker compose up -d
```

### 2. Verificar que el bot está ARMED y conectado

```bash
curl http://127.0.0.1:8000/health
```

Respuesta esperada: `{"status":"ok","uptime_seconds":...}`

```bash
curl http://127.0.0.1:8000/status \
  -H "Authorization: Bearer $(grep APEX_DASHBOARD_TOKEN .env | cut -d= -f2)"
```

Campos clave a mirar:
- `"circuit_breaker": "armed"` → si dice "tripped", resetear (ver abajo)
- `"connector": "alpaca"` → conectado
- `"account": {"equity": ~99999}` → cuenta paper activa

### 3. Si el circuit breaker está tripped al inicio

Ocurre cuando la DB TimescaleDB no tiene registro de posiciones que sí están en Alpaca. Solución:

```bash
curl -X POST http://127.0.0.1:8000/breaker/reset \
  -H "Authorization: Bearer $(grep APEX_DASHBOARD_TOKEN .env | cut -d= -f2)" \
  -H "Content-Type: application/json" \
  -d '{"operator":"franco"}'
```

### 4. Abrir el Grafana para ver lo que hace el bot

URL: `http://localhost:3000`  
Usuario: admin (definido en `.env` como `GRAFANA_USER`)  
Contraseña: la que pusiste en `.env` como `GRAFANA_PASSWORD`

Dashboard → Carpeta **APEX** → **APEX Trading**

Paneles disponibles:
| Panel | Qué muestra |
|---|---|
| Circuit Breaker | Verde = ARMED, Rojo = TRIPPED |
| Account Equity | Equity en USD en tiempo real |
| Open Positions | Cuántas posiciones abiertas (máx 3) |
| ML Model Accuracy | Precisión del meta-learner (empieza en N/A, crece durante el día) |
| Equity Over Time | Curva de equity desde el arranque |
| Signals Generated | Señales por estrategia y tipo (ENTER_LONG, EXIT_SHORT, etc.) |
| Orders Submitted | Órdenes enviadas por minuto |
| Risk Rejections | Rechazos del motor de riesgo (normal ver algunos) |
| Bar/Signal Latency | Tiempo quote→bar→señal (debería ser < 1 segundo) |

---

## Qué va a hacer el bot el lunes

### Estrategia activa: mean_reversion

**Símbolos monitoreados:** AAPL, MSFT, SPY, NVDA, TTWO, QQQ

**Lógica de entrada:**
- Compra cuando el precio toca la banda inferior de Bollinger (20 períodos, 2σ) Y el RSI ≤ 30 (sobreventa)
- Vende cuando el precio toca la banda superior Y el RSI ≥ 70 (sobrecompra)
- Sale de largo cuando el precio vuelve a la media de Bollinger
- Sale de corto ídem

**Controles de riesgo activos:**
- Máximo 3 posiciones abiertas simultáneas
- Máximo 5% del equity por posición
- Stop loss automático = ATR × 1.5
- Si el drawdown cae 20% → circuit breaker se tripa, bot para

**Warm-up automático:**  
Al arrancar, el bot descarga los últimos 80 minutos de datos históricos de cada símbolo desde Alpaca. Así los indicadores (Bollinger, RSI, ATR) ya están cargados desde el primer minuto. Sin warm-up, el bot necesitaría 20 minutos de barras en vivo antes de poder operar.

**El mercado abre 09:30 ET.** El bot empezará a evaluar señales casi inmediatamente.

---

## TTWO — El trade de GTA VI

Take-Two Interactive (TTWO) es la holding de Rockstar Games. El lanzamiento de GTA VI impacta directamente el precio de la acción.

**Lo que hace el bot automáticamente:**
1. Monitorea TTWO junto con los otros símbolos
2. Lee noticias de Alpaca/Benzinga sobre TTWO en tiempo real (con sentiment VADER)
3. Si el precio cae a la banda inferior de Bollinger con RSI ≤ 30 → entra largo
4. Noticias con `sentiment.compound > 0.5` sobre TTWO → refuerzan la señal

**Lo que NO hace el bot (todavía):**
- No entra en posiciones grandes basado en eventos catalíticos (el módulo AI Research existe pero está desactivado porque requiere API key de OpenAI y FMP)
- No interpreta noticias de GTA VI como catalizador para aumentar el tamaño de la posición

**Si querés aprovechar el catalizador de GTA VI manualmente:**
El bot tiene un límite de 5% por posición. Para TTWO, si aparece una noticia muy bullish (release confirmada, ventas record, etc.) podés evaluar aumentar ese límite temporalmente en `config/settings.yaml`:
```yaml
risk:
  rules:
    max_position_size_pct: 0.10   # 10% para una posición de convicción alta
```
Y luego rebuilding + restart del container. Pero ojo con el riesgo.

---

## Noticias — Estado actual

| Fuente | Estado | Qué trae |
|---|---|---|
| Alpaca/Benzinga API | ✅ Funcionando | 20 artículos/ciclo, taggeados por símbolo con sentiment |
| MarketWatch RSS | ✅ Funcionando | 10 artículos/ciclo |
| Yahoo Finance RSS | ❌ Rate limit (429) | No disponible |
| Reuters RSS | ❌ URL rota (404) | No disponible |

El bot lee noticias cada 2 minutos. Las noticias más recientes se ven en:
- Dashboard Grafana (próximamente panel de news)
- Endpoint REST: `curl http://127.0.0.1:8000/news -H "Authorization: Bearer <token>"`

---

## Logs en vivo

```bash
# Ver todo
docker compose logs apex-trader -f

# Solo señales y órdenes
docker compose logs apex-trader -f | grep -i "signal\|order\|fill\|trade"

# Solo noticias con sentiment fuerte
docker compose logs apex-trader -f | grep -i "news"
```

---

## Resumen de cambios de este fin de semana

| Fecha | Commit | Qué se hizo |
|---|---|---|
| 2026-05-30 AM | `42c555c` | Docker funcionante: fix host binding, token, .dockerignore, Python 3.12, vaderSentiment, python-telegram-bot |
| 2026-05-30 AM | `42c555c` | Bug fix: `event.detail` → `event.message` en notificación de circuit breaker |
| 2026-05-30 AM | `42c555c` | Nuevo endpoint: `POST /breaker/reset` (Bearer auth) |
| 2026-05-30 AM | `42c555c` | Runbook operacional completo: `RUNBOOK_DOCKER.md` |
| 2026-05-30 PM | `46ae574` | Fix bug: codec 'news' faltaba en Redis bus — noticias nunca llegaban a consumers |
| 2026-05-30 PM | `46ae574` | Nuevo: Alpaca News API — 20 artículos/ciclo taggeados a AAPL/MSFT/SPY/NVDA/TTWO/QQQ |
| 2026-05-30 PM | `46ae574` | Nuevo: Historical warm-up — bot carga 80 barras históricas al arrancar |
| 2026-05-30 PM | `46ae574` | Nuevo: TTWO y NVDA y QQQ agregados al universo de trading |
| 2026-05-30 PM | `46ae574` | Nuevo: Grafana dashboard — 10 paneles en `http://localhost:3000` |

---

## Estructura de puertos (referencia rápida)

```
http://127.0.0.1:8000   → APEX Dashboard API (Bearer token en .env)
http://127.0.0.1:9091   → Métricas Prometheus (raw)
http://127.0.0.1:9090   → Prometheus UI
http://localhost:3000    → Grafana (credenciales en .env)
```
