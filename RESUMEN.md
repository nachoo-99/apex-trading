# APEX TRADING — Resumen del proyecto

## Misión

Construir un bot de trading algorítmico **autónomo, multi-broker y auto-mejorable** que opere 24/7 sobre acciones (Alpaca), cripto (Binance) y acciones argentinas (IOL), siguiendo reglas de riesgo estrictas, aprendiendo de cada trade cerrado y tolerando fallas de cualquier subsistema sin interrumpir la operación.

La mirada es simple: *un operador humano no puede competir con un sistema que nunca duerme, jamás olvida una regla y se reescribe a sí mismo cada seis horas*. APEX apunta a ser ese sistema.

## Objetivo

Operar capital real con un Sharpe sostenido y una disciplina de riesgo que un humano no puede ejecutar manualmente. Concretamente:

- Ejecutar las señales de 2+ estrategias independientes (momentum + mean reversion) filtradas por un circuit breaker de riesgo y un meta-learner que veta señales de baja probabilidad de éxito.
- Mantener drawdown máximo por debajo del 20% peak-to-trough como halt automático.
- Nunca exceder 5% del equity en una sola posición ni 70% de exposición bruta.
- Re-entrenar el modelo de clasificación cada 6 horas sobre los trades cerrados y activar la nueva versión solo si la precisión fuera-de-muestra supera el 55%.
- Observabilidad completa: Prometheus, Grafana, Telegram alerts y dashboard FastAPI con WebSocket live.

## Principios no-negociables (reglas de tolerancia a fallas)

1. **Idempotencia de órdenes:** toda orden lleva un `client_order_id` UUID y la base de datos tiene un constraint `UNIQUE` — reenviar la misma orden nunca ejecuta dos veces.
2. **Broker como fuente de verdad al arrancar:** el reconciler sincroniza posiciones contra el broker antes de habilitar trading.
3. **Circuit breakers de dos niveles:** el breaker de conector (CLOSED/HALF_OPEN/OPEN con auto-recovery) protege contra fallas transitorias; el breaker de riesgo (ARMED/TRIPPED con reset manual) detiene todo trading ante violaciones de reglas.
4. **Decimal en todo valor monetario:** nunca float — para evitar errores de redondeo acumulados.
5. **Degradación graceful:** si Redis, Postgres, FastAPI, Prometheus, sklearn, feedparser, VADER o aiohttp faltan, cada subsistema se apaga limpiamente y el trader sigue operando.
6. **Reset manual del breaker de riesgo:** una vez disparado, solo un operador humano lo re-arma — el sistema nunca se auto-perdona.

## Estructura del proyecto

```
apex-trading/
├── config/                     # pydantic-settings + settings.yaml + env vars
├── connectors/                 # BrokerConnector ABC + Alpaca (paper) + stubs Binance/IOL
│   ├── base.py                 # interfaz común, retry, circuit breaker de conector, heartbeat
│   ├── alpaca.py               # REST + WebSocket, traducción de errores a ConnectorError
│   ├── binance.py, iol.py      # stubs Phase 2, levantan ConnectorError
│   └── __init__.py             # factory build_connector(settings)
├── models.py                   # Side/OrderType/OrderStatus/SignalAction/MarketRegime +
│                               # Signal, Order, Fill, Position, Trade, AccountSnapshot, Quote
├── risk/
│   ├── engine.py               # RiskEngine con 6 reglas + record_trade_result
│   ├── circuit_breaker.py      # RiskCircuitBreaker ARMED/TRIPPED async-safe
│   └── reconciler.py           # PositionReconciler (sync_on_startup + loop periódico)
├── db/
│   ├── schema.sql              # TimescaleDB: enums + hypertables + tables + índices
│   └── repository.py           # DAO async sobre asyncpg (idempotente por client_order_id)
├── streaming/                  # Redis Streams: bus + producer + consumer group + DLQ + codec
│   ├── bus.py                  # RedisBus.ensure_group / producer / consumer (retries a DLQ)
│   └── codec.py                # Envelope versionado: {v, kind, ts, id, payload}
├── feeds/
│   ├── aggregator.py           # OHLCVAggregator (puro, testeado, descarta quotes tardíos)
│   └── market_feed.py          # MarketDataFeed: connector → aggregator → bus
├── strategies/
│   ├── base.py                 # BaseStrategy ABC + StrategyContext + StrategyState
│   ├── features.py             # EMA, RSI, ATR, Bollinger, ADX — pure-Decimal, sin numpy
│   ├── momentum.py             # EMA crossover + ADX gate — hard gate: silencioso en RANGING
│   ├── mean_reversion.py       # Bollinger+RSI, TP=BB_media+0.5×ATR (R:R ~1.1:1) — hard gate: silencioso en TRENDING
│   └── registry.py             # build_enabled_strategies(settings)
├── execution/
│   └── engine.py               # ExecutionEngine: signal → risk → broker → ledger
├── learning/
│   ├── regime.py               # RegimeDetector por umbrales (HMM opcional)
│   ├── meta_learner.py         # RandomForestClassifier por estrategia, degrada neutral
│   └── loop.py                 # LearningLoop: reentrena cada N horas, activa si OOS ≥ umbral
├── news/
│   └── feed.py                 # RSS poller + sentiment (VADER o lexicón curado)
├── ai_research/
│   ├── catalyst_engine.py      # FMP fundamentals + market context + news scoring
│   └── tradingagents_client.py # TradingAgentsGraph wrapper — Buy/OW/Hold/UW/Sell → score 85…15
├── monitoring/
│   ├── logging.py              # structlog JSON/console + BootLogger spec-verbatim
│   ├── metrics.py              # Prometheus: órdenes, señales, riesgo + Sharpe/WR/R:R/régimen/TA
│   ├── performance.py          # PerformanceTracker: Sharpe, win rate, R:R, EV — corre cada 5 min
│   └── notifier.py             # TelegramNotifier, fire-and-forget, nunca bloquea
├── api/
│   └── app.py                  # FastAPI: /health /status /positions /catalyst /conviction /metrics /ws
├── main.py                     # orquestador: arma todo, honra kill-switch, maneja SIGINT/SIGTERM
├── scripts/
│   └── boot_sim.py             # smoke test offline (stub del connector)
├── tests/                      # 82 tests: models, risk, circuit breaker, codec, aggregator,
│                               # strategies, execution, learning
├── docker-compose.yml          # Postgres+TimescaleDB + Redis + Grafana + Prometheus
├── pyproject.toml
└── README.md
```

## Flujo de datos (el pipeline completo)

```
PRE-MARKET (1x/día):
  TradingAgentsClient.analyze(symbol) → ConvictionResult (Buy…Sell)
    → Prometheus apex_tradingagents_score{symbol}
    → API GET /conviction/{symbol}

INTRADAY cada 30 min:
  CatalystEngine.scan_symbol(symbol) → CatalystReport (FMP score 0-100)
    → API GET /catalyst/{symbol}

CADA MINUTO (vivo):
  Broker WS → Quote → OHLCVAggregator → Bar → RedisBus (market_data)
    → RegimeDetector.observe() → MarketRegime (RANGING/TRENDING/VOLATILE/UNKNOWN)
    → Strategies.on_bar() [hard gate por regime]
      → MeanReversionStrategy — activa solo si NOT TRENDING
      → MomentumStrategy     — activa solo si NOT RANGING
    → Signal → RiskEngine.check → ExecutionEngine
    → Order (UUID idempotente) → BrokerConnector.place_order
    → Fill → Postgres (trades) + RedisBus (fills)
    → Trade cerrado → LearningLoop (cada 6h) → nuevo modelo activo

CADA 5 min:
  PerformanceTracker → Sharpe / Win Rate / R:R / EV por estrategia
    → Prometheus: apex_sharpe_ratio, apex_win_rate_pct, apex_rr_ratio, apex_expected_value_usd
```

El bus de Redis separa productores de consumidores: cada módulo puede reiniciarse sin perder mensajes (XREADGROUP + PEL + ACK + DLQ después de N reintentos).

## Cómo ejecutar el proyecto

### Opción 1 — Smoke test offline (sin broker, sin Docker)

Para ver el boot banner y validar que el orquestador arma todo bien:

```bash
cd apex-trading
pip install -e .
python scripts/boot_sim.py
```

Salida esperada:
```
[INFO] Connected to Alpaca paper trading
[INFO] Risk engine initialized: max_dd=20%, max_pos=3
[INFO] Circuit breaker: ARMED
[INFO] Reconciler: positions synced (0 open)
[INFO] Awaiting market data...
```

### Opción 2 — Paper trading con infraestructura real

1. Levantar Postgres, Redis, Grafana, Prometheus:
   ```bash
   docker compose up -d
   ```
2. Aplicar el schema:
   ```bash
   psql -h localhost -U apex -d apex -f db/schema.sql
   ```
3. Exportar credenciales:
   ```bash
   export ALPACA_API_KEY=...
   export ALPACA_API_SECRET=...
   export POSTGRES_PASSWORD=apex
   export REDIS_URL=redis://localhost:6379/0
   ```
4. Arrancar el trader:
   ```bash
   python main.py --mode paper
   ```
5. Abrir el dashboard: `http://localhost:8000/status`

### Opción 3 — Dry-run (construye órdenes pero no las envía)

```bash
python main.py --mode dry-run
```

Útil para correr estrategias sobre datos vivos y ver qué hubiera operado, sin ejecutar.

### Flags útiles

- `--no-api` — no levanta el dashboard FastAPI (menor footprint)
- `--no-bus` — skip Redis (corre end-to-end en memoria, útil para tests offline)
- `--config path/to/settings.yaml` — override del archivo de config

## Tests

```bash
pytest -q tests/
```

98 tests en 10 módulos:

| Módulo | Tests | Qué cubre |
|---|---|---|
| `test_models.py` | 20 | Signal/Order/Fill/Position/Trade — validaciones pydantic, P&L, cierres |
| `test_risk_engine.py` | 14 | Las 6 reglas + record_trade_result + cooldown tras pérdida |
| `test_circuit_breaker.py` | 11 | Transiciones ARMED↔TRIPPED, listeners, reset operador |
| `test_aggregator.py` | 6 | Bucket boundaries, late quotes, multi-symbol |
| `test_streaming_codec.py` | 5 | Envelope round-trip, Decimal preservation, unknown kind |
| `test_strategies.py` | 5 | Momentum crossover, mean reversion band touch, confidence boost, regime gates |
| `test_execution_engine.py` | 4 | Approved path, dry-run, tripped breaker rejection, UUID unicidad |
| `test_learning.py` | 10 | Regime detector, meta-learner training, news sentiment |
| `test_ai_research.py` | 11 | CatalystEngine, FMP rule-based scoring, source policy |
| `test_dry_run_connector.py` | 12 | DryRunConnector orders, fills, positions |

## Tareas completadas (28/28)

**Fase 1 — núcleo de trading:**

1. Scaffolding + pyproject.toml
2. Modelos de dominio compartidos
3. BrokerConnector ABC
4. AlpacaConnector (paper) con retry/CB/heartbeat
5. RiskEngine con las 6 reglas
6. docker-compose + config
7. Tests unitarios de RiskEngine
8. Verificación de tests
9. Proyecto apex-trading + infra
10. Config loader (pydantic-settings + YAML)
11. Modelos: Signal, Order, Fill, Position, Trade
12. Connectors: ABC + Alpaca con CB + heartbeat
13. Capa de riesgo completa (engine + breaker + reconciler)
14. Capa DB (TimescaleDB + repository async)
15. Logging estructurado + orquestador main.py
16. Tests de models, risk engine, circuit breaker
17. Verificación: suite + simulación de boot

**Fase 2 — plataforma productiva:**

18. Bus Redis Streams (producer + consumer + DLQ)
19. Market data feed + OHLCV aggregator
20. Framework de estrategias + Momentum + MeanReversion
21. Execution engine (signal → risk → broker)
22. Módulo de aprendizaje (HMM + RandomForest meta-learner)
23. Pipeline de news + sentiment
24. Telegram notifications + Prometheus exporter
25. FastAPI dashboard con WebSocket broadcast
26. Overhaul de main.py para cablear todo
27. Tests de streams/strategies/execution/learning
28. Verificación full-suite + boot end-to-end

## Estado al 4 de junio 2026 — punto de inflexión

El sistema pasó de "funcional" a orientado a **sistema excepcional**. Cambios del 4/6:

| Cambio | Módulo | Impacto |
|---|---|---|
| R:R mean reversion 0.7→1.1 | `strategies/mean_reversion.py` | +50% ganancia por trade ganador |
| Hard regime gates | `mean_reversion.py`, `momentum.py` | Elimina trades en contexto incorrecto |
| Sharpe tracker en tiempo real | `monitoring/performance.py` | Métrica objetiva de calidad del sistema |
| TradingAgents modo pasivo | `ai_research/tradingagents_client.py` | Conviction scores pre-market con Claude |
| 7 paneles nuevos en Grafana | `infra/grafana/` | Sharpe, WR, R:R, EV, régimen, TA scores |

**Criterio de go-live actualizado:** Sharpe > 1.5 por 2 meses consecutivos + 500 trades + sin drawdown trip.

## Para llegar a producción real

Son decisiones operativas, no código faltante:

1. Deploy en Oracle Cloud (semana 2, 8-12 junio) — seguir `DEPLOY_ORACLE.md`.
2. Acumular 500 trades cerrados — el meta-learner opera neutral hasta entonces.
3. Monitorear el reconciler durante la primera semana — cualquier drift > $10 dispara el breaker.
4. Verificar correlación conviction score vs win rate en semana 4 antes de activar TradingAgents como filtro.

## Fase 3+ (futuras extensiones)

Estrategia de sentimiento en vivo consumiendo `stream:news`, ensemble con voting de estrategias, backtester histórico con replay de Postgres, execution real en Binance/IOL (connectors son stubs hoy), portfolio optimization con Kelly fraction, LSTM reemplazando al HMM para régimen, activación de TradingAgents como filtro duro.
