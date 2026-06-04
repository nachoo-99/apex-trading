# APEX TRADING — Roadmap operacional

**Actualizado:** 2026-06-04 01:01
**Estado actual:** paper trading activo, stack Docker verificado, dos estrategias activas, Oracle Cloud pendiente semana 2

---

## PUNTO DE INFLEXION — 4 de junio 2026, 01:01

Esta sesión marcó el cambio de objetivos: de "que el bot funcione" a "construir un sistema excepcional".

### Diagnóstico del sistema anterior

| Problema | Impacto | Estado |
|---|---|---|
| Mean reversion R:R 0.7:1 | Con 60% win rate apenas cubre costos | **Corregido** |
| Ambas estrategias activas en cualquier régimen | Trades mediocres en contexto incorrecto | **Corregido** |
| Sin tracking de Sharpe en tiempo real | No sabíamos si el sistema tenía edge | **Corregido** |

### Los tres cambios implementados (4/6)

**1. Fix R:R mean reversion (0.7:1 → ~1.1:1)**
- Take profit cambiado de `bollinger_middle` a `bollinger_middle + 0.5×ATR`
- Impacto: el mismo win rate ahora genera ~50% más ganancia

**2. Hard regime gates — cada estrategia en su contexto**
- Mean reversion: silenciosa en TRENDING (señales falsas en tendencia)
- Momentum: silencioso en RANGING (whipsaws en mercado lateral)
- Impacto esperado: win rate +8-12 puntos al eliminar trades en contexto incorrecto

**3. Tracking de Sharpe en tiempo real**
- Nuevo módulo `monitoring/performance.py` — calcula cada 5 minutos
- Métricas nuevas: Sharpe, Win Rate por estrategia, R:R realizado, Valor Esperado por trade, Régimen por símbolo
- Grafana: nueva fila "Hacia el Sistema Excepcional" con todos estos paneles

### El criterio de éxito cambió

```
ANTES:  win rate > 48% AND Sharpe > 0.3
AHORA:  win rate > 58% AND Sharpe > 1.0
```

La diferencia es la distancia entre "el bot no pierde" y "el bot genera un ingreso predecible".

### La fórmula para saber cuánto vas a ganar

Una vez que el sistema tenga Sharpe real medido sobre 200+ trades:

```
Capital necesario = ingreso mensual objetivo / retorno mensual del sistema (%)

Ejemplos con Sharpe 1.0-1.5 (retorno ~2-3% mensual):
  $5.000/mes  → necesitás $165k-$250k
  $10.000/mes → necesitás $330k-$500k
  $20.000/mes → necesitás $660k-$1M
```

Antes de ese número, cualquier proyección es sobre aire. El Sharpe real te dará el número correcto.

---

---

## Estado del sistema hoy

| Componente | Estado |
|---|---|
| Stack Docker (local) | Funcional — 5 containers healthy |
| Estrategia mean_reversion | Activa — 6 simbolos |
| Estrategia momentum | Activa — 4 simbolos (AAPL, MSFT, NVDA, SPY) |
| AI Research (FMP) | Activo — scan cada 30 min, sin OpenAI |
| Meta-learner | Neutral hasta 500 trades cerrados |
| Cuenta Alpaca Paper | $100,000 USD, circuit breaker ARMED |
| Tests | 98/98 pasando |

---

## Semana 1 — 1 junio al 5 junio (primera semana de trading real)

**Objetivo: observar, no tocar. Conseguir los primeros datos reales.**

### Lunes 1 junio — arranque

```powershell
cd D:\bot\apex-trading
docker compose up -d
docker compose ps          # todos deben mostrar healthy
curl http://127.0.0.1:8000/health
```

Verificar en `/status` (con Bearer token del .env):
- `circuit_breaker: armed`
- `connector: alpaca`
- `account.equity: ~99999`

Abrir Grafana: `http://localhost:3000` → carpeta APEX → APEX Trading

### Cada dia de esta semana

Revisar logs 1 vez al dia (10 minutos):
```powershell
# Señales y ordenes
docker compose logs apex-trader | grep -i "signal\|order\|fill\|trade"

# FMP catalyst scores
curl http://127.0.0.1:8000/catalyst -H "Authorization: Bearer <TOKEN>"
```

Anotar en un lugar:
- Cuantas señales genero mean_reversion
- Cuantas señales genero momentum
- Cuantas ordenes se ejecutaron
- Circuit breaker: tripo o no?

### Fin de semana 5-6 junio — primera revision

Preguntas a responder con los datos reales:
1. ¿Cual estrategia genero mas señales?
2. ¿Win rate real (aunque sea con pocos trades)?
3. ¿El bot opero en las horas de mayor volumen (9:30-11:00 y 14:00-16:00 ET)?
4. ¿Hubo alguna orden rechazada por el risk engine?

---

## Semana 2 — 8 junio al 12 junio (deploy a la nube)

**Objetivo: bot corriendo 24/7 en Oracle Cloud, PC local apagada.**

### Lunes 8 junio - Martes 9: crear cuenta Oracle Cloud

1. Ir a `cloud.oracle.com` → crear cuenta gratuita
   - Piden tarjeta de credito como verificacion, NO cobra
   - Elegir region: US East (Ashburn) o US West — los dos tienen A1 free
2. Crear VM Ampere A1:
   - Shape: `VM.Standard.A1.Flex`
   - OCPU: 4, RAM: 24 GB
   - Image: Ubuntu 22.04 (arm64)
   - Boot volume: 100 GB
   - Public IP: SI
   - SSH key: tu clave publica
3. Seguir `DEPLOY_ORACLE.md` paso a paso

### Miercoles 10: configurar y levantar

```bash
ssh ubuntu@<PUBLIC_IP>
cd /opt/apex-trading
sudo nano .env          # llenar todas las keys
sudo systemctl enable --now apex-trading
docker compose ps       # verificar 5 containers healthy
```

### Jueves 11 - Viernes 12: verificar que la VM corre sola

- Apagar la PC local
- Confirmar desde el celular que Grafana responde: `http://<PUBLIC_IP>:3000`
- Si configuraste Telegram: verificar que llegan alertas

### Checklist de verificacion en la VM

```bash
# Desde la VM (o via SSH tunnel):
curl http://localhost:8000/health          # {"status":"ok"}
curl http://localhost:9091/metrics         # metricas Prometheus
docker logs apex-trader | grep "Connected" # connected to Alpaca
docker logs apex-trader | grep "Reconciler" # posiciones sincronizadas
```

---

## Semana 3 — 15 junio al 19 junio (primera evaluacion y primer escalado)

**Objetivo: evaluar con datos reales y decidir si escalar posiciones.**

### Metricas a calcular

Con 2 semanas de trades, calcular:

```
Win rate = trades ganadores / total trades
Sharpe diario = promedio(P&L diario) / desvio_estandar(P&L diario) * sqrt(252)
Drawdown max = (equity_minimo - equity_maximo) / equity_maximo * 100
```

### Criterio de escalado Fase 1 → Fase 2

**Si se cumplen las tres condiciones (criterios actualizados 4/6):**
- Win rate > 58% (nuevo umbral — con R:R 1.1:1 el breakeven es ~47%, pero queremos margen)
- Sharpe > 1.0 (antes: 0.3 — nuevo estándar para sistema excepcional)
- Circuit breaker no se tripo por drawdown

**Entonces cambiar en `config/settings.yaml` en la VM:**
```yaml
risk:
  rules:
    max_position_size_pct: 0.07   # de 5% a 7%
    max_open_positions: 4          # de 3 a 4
```

Despues reiniciar:
```bash
sudo systemctl restart apex-trading
```

Esto sube la exposicion maxima de **$15,000 (15%)** a **$28,000 (28%)**.

**Si los resultados son negativos:** NO escalar. Revisar logs y entender por que antes de tocar parametros.

---

## Semana 4 — 22 junio al 26 junio (ajuste fino + enriquecimiento AI)

**Objetivo: primera decision informada sobre el sistema + integrar TradingAgents como capa de AI pre-market.**

### Evaluacion con 3 semanas de datos

| Resultado | Accion |
|---|---|
| Sharpe > 0.5, win rate > 52% | Continuar en Fase 2, preparar Fase 3 |
| Sharpe entre 0 y 0.5 | Mantener, acumular mas trades |
| Sharpe negativo | Revisar estrategia dominante, posible ajuste de parametros |
| Circuit breaker tripado 2+ veces | Bajar `max_position_size_pct` a 0.03, investigar |

### Integracion TradingAgents (enriquecimiento AI — NO reemplaza nada)

**Repo:** https://github.com/TauricResearch/TradingAgents.git  
**Package:** `tradingagents` v0.2.5

TradingAgents agrega una capa de analisis multi-agente LLM que corre **una vez por dia, antes de que abra el mercado**. No toca las estrategias, el risk engine, ni el execution engine. Solo enriquece el scoring de AI research existente.

#### Arquitectura de agentes a incorporar

```
analysts/    → Fundamentals Analyst, Sentiment Analyst, News Analyst, Technical Analyst
researchers/ → debate bull vs bear (stress-test de la tesis de inversion)
risk_mgmt/   → debate aggressive / conservative / neutral sobre el trade
trader/      → sintetiza todo → decision final BUY / SELL / HOLD + conviction score
```

#### Como cambia el flujo

```
ANTES:
  FMP scan cada 30 min → catalyst bias → estrategia ejecuta o no

DESPUES:
  Pre-market (10:00-10:30 ARG):
    TradingAgents.propagate(symbol) → conviction score por simbolo
      └─ bull/bear debate → risk debate → BUY/SELL/HOLD

  Intraday cada 30 min (como siempre):
    FMP catalyst scan → bias score

  Señal de estrategia:
    mean_reversion / momentum filtra por catalyst_score AND conviction_score → ejecuta
```

#### Compatibilidad con el stack actual

| Componente | Compatible |
|---|---|
| LLM | Claude via `langchain-anthropic` (sin OpenAI key) |
| Cache | Usa Redis — mismo `apex-redis` ya corriendo |
| Python | >=3.10 ✓ |
| Ejecucion | Solo pre-market — no afecta latencia intraday |

#### Lo que NO incorporamos de TradingAgents

- yfinance → usamos Alpaca + FMP
- backtrader → tenemos nuestro execution engine
- CLI propio → usamos nuestra API en FastAPI
- El grafo completo en tiempo real → demasiado lento, solo pre-market

#### Pasos de implementacion (semana 22-26 junio)

1. Agregar `tradingagents` a `pyproject.toml`
2. Crear `ai_research/tradingagents_client.py` — wrapper que llama `ta.propagate()` y exporta conviction score
3. Modificar `ai_research/catalyst.py` para combinar FMP score + conviction score
4. Agregar panel en Grafana: "TradingAgents Conviction Score por simbolo"
5. Rebuild imagen Docker y deploy en Oracle Cloud
6. Monitorear 1 semana antes de usar el conviction score como filtro duro

#### Por que semana 4 y no antes

- Semanas 1-3: datos baseline limpios — introducir nueva variable ahora contamina el analisis
- Semana 2: Oracle Cloud deploy es suficiente complejidad
- Semana 4: con 3 semanas de baseline se puede medir el impacto del enriquecimiento
- Mes 2 (Julio): escalar posiciones con la AI ya mejorada

---

## Mes 2 — Julio 2026 (escalado a Fase 3)

**Requisito: 200+ trades cerrados**

```yaml
risk:
  rules:
    max_position_size_pct: 0.08   # 8% por posicion
    max_open_positions: 5          # hasta 5 simultaneas
    # Exposicion maxima: 40%
```

El meta-learner empieza a tener datos significativos alrededor de 200 trades.
Despues de 500 trades se activa completamente y filtra señales de baja probabilidad.

**AI Research:** TradingAgents ya corriendo y validado desde semana 4. Si el conviction score
mejoro el win rate respecto al baseline de junio, considerar usarlo como filtro obligatorio
(no solo informativo) para señales de entrada.

---

## Mes 3 — Agosto 2026 (meta-learner activo)

**Requisito: 500+ trades cerrados**

A partir de aqui el sistema se auto-mejora:
- El meta-learner filtra señales con baja probabilidad historica
- El regime detector mejora con mas datos
- El learning loop reentrena cada 6 horas

```yaml
risk:
  rules:
    max_position_size_pct: 0.10   # 10% por posicion
    max_open_positions: 5          # max 50% exposicion
```

---

## Cuando considerar dinero real

Las **tres condiciones deben cumplirse juntas**, no solo una:

| Condicion | Como verificarlo |
|---|---|
| 500+ trades cerrados | Grafana → panel "Progreso hacia Go-Live" |
| 3 meses sin trip por drawdown | Logs del circuit breaker — cero eventos `RiskTripReason.DRAWDOWN` |
| Sharpe > 1.5 por 2 meses consecutivos | Grafana → panel "Sharpe Ratio Evolución Histórica" (actualizado 4/6: subimos de 0.8 a 1.5) |

**Cuando esten las tres:** empezar con **$5,000-10,000 reales** en Alpaca Live, NO el capital completo. Mismos parametros de Fase 1 (5% por posicion).

Cambiar a live en el `.env` de la VM:
```env
ALPACA_PAPER=false
DRY_RUN=1          # primero 48hs en dry-run con keys reales
```

Verificar 48 horas que las señales son correctas, despues:
```env
DRY_RUN=0
```

---

## Tabla de posiciones por fase

| Fase | Periodo | Pos. size | Max pos. | Exposicion max | Requisito |
|---|---|---|---|---|---|
| 1 | Junio semana 1-3 | 5% ($5k) | 3 | 15% | — |
| 2 | Junio semana 3+ | 7% ($7k) | 4 | 28% | Win rate > 48%, Sharpe > 0.3 |
| 3 | Julio | 8% ($8k) | 5 | 40% | 200+ trades |
| 4 | Agosto | 10% ($10k) | 5 | 50% | 500+ trades, meta-learner activo |
| Live | Septiembre+ | 5% real | 3 | 15% | Sharpe > 0.8 x 2 meses |

---

## Regla de oro para escalar

**Nunca cambiar dos parametros al mismo tiempo.**
Cambias uno, esperás 1 semana de datos, evaluás el impacto, recien entonces cambias el siguiente.

---

## Instrumentos actuales y sugerencias futuras

### Activos ahora
| Simbolo | Tipo | Por que |
|---|---|---|
| AAPL | Accion grande | Alta liquidez, mean reversion y momentum |
| MSFT | Accion grande | Alta liquidez, sectorial con AAPL |
| SPY | ETF S&P500 | Referencia de mercado, bueno para MR |
| NVDA | Accion grande | Alta volatilidad, momentum fuerte |
| TTWO | Accion mediana | Catalyst play GTA VI (solo MR) |
| QQQ | ETF NASDAQ | Correlacionado con NVDA/MSFT (solo MR) |

### Para evaluar en Mes 2 (si los resultados son positivos)
| Simbolo | Tipo | Ventaja |
|---|---|---|
| GLD | ETF Oro | Ciclos claros, excelente para mean reversion |
| AMZN | Accion grande | Alta liquidez, reacciona a macro |
| META | Accion grande | Alta beta, momentum fuerte |

### No recomendado por ahora
- TQQQ/SQQQ: leveraged ETFs, drawdown 3x — esperar al meta-learner activo
- Binance/crypto: conector en stub, requiere implementacion
- IOL (acciones argentinas): conector en stub, requiere implementacion

---

## Comandos operativos de referencia rapida

```bash
# Ver estado del stack
docker compose ps

# Logs en vivo
docker compose logs apex-trader -f

# Solo señales y ordenes
docker compose logs apex-trader -f | grep -i "signal\|order\|fill"

# Resetear circuit breaker (si se tripo)
curl -X POST http://127.0.0.1:8000/breaker/reset \
  -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"operator":"franco"}'

# Ver reportes catalyst (FMP)
curl http://127.0.0.1:8000/catalyst -H "Authorization: Bearer <TOKEN>"

# Kill switch de emergencia (en .env de la VM)
# KILL_SWITCH=1 → sudo systemctl restart apex-trading

# Actualizar el bot en la VM
cd /opt/apex-trading
git pull
sudo systemctl restart apex-trading

# Backup de la base de datos
docker exec apex-timescaledb pg_dump -U apex apex | gzip > apex-$(date +%F).sql.gz
```

---

## Documentacion del proyecto

| Archivo | Para que sirve |
|---|---|
| `README.md` | Quickstart local, estructura del proyecto |
| `DEPLOY_ORACLE.md` | Deploy paso a paso en Oracle Cloud Free |
| `RUNBOOK_DOCKER.md` | Operaciones diarias con Docker |
| `ROADMAP.md` | Este archivo — plan semana a semana |
| `RESUMEN.md` | Arquitectura tecnica detallada |
| `DIRECTORIO.md` | Arbol de archivos del proyecto |
