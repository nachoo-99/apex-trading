# APEX TRADING — Directorio del proyecto

**Ubicación:** `D:\bot\apex-trading\`
**Totales:** 70 archivos · ~9.500 líneas de Python · ~12.000 líneas totales (incluye YAML/SQL/MD)

---

## Árbol completo

```
apex-trading/
│
├── README.md                              Quickstart (ejecución local)
├── RESUMEN.md                             Visión completa: misión, estructura, cómo correr
├── DEPLOY_ORACLE.md                       Guía paso-a-paso para desplegar gratis en Oracle Always Free
├── DIRECTORIO.md                          Este archivo
├── pyproject.toml                         Paquete Python + dependencias
├── .env.example                           Plantilla de credenciales (copiar a .env, nunca commitear)
├── .gitignore                             Bloquea .env, __pycache__, etc.
│
├── Dockerfile                             Imagen multi-arch (arm64 + amd64), non-root, tini, healthcheck
├── docker-compose.yml                     Stack producción: redis + timescaledb + apex-trader + prometheus + grafana
│
├── main.py                                Orquestador: cablea bus + feed + strategies + exec + learning + news + api
├── models.py                              Enums y modelos pydantic compartidos
│                                          (Side, OrderType, OrderStatus, SignalAction, MarketRegime,
│                                           Signal, Order, Fill, Position, Trade, AccountSnapshot, Quote)
│
├── config/                                pydantic-settings + settings.yaml + override por env
│   ├── __init__.py
│   ├── settings.py                        Schema tipado: RuntimeConfig, RiskConfig, RiskRules, VarConfig, etc.
│   └── settings.yaml                      Valores por defecto editables
│
├── connectors/                            Brokers (ABC + Alpaca real, stubs Binance/IOL)
│   ├── __init__.py                        Factory build_connector(settings)
│   ├── base.py                            BrokerConnector ABC + retry + circuit breaker conector + heartbeat
│   ├── alpaca.py                          REST + WebSocket, traduce errores a ConnectorError
│   ├── binance.py                         Stub fase 2 (levanta ConnectorError)
│   └── iol.py                             Stub fase 2 (acciones argentinas)
│
├── risk/                                  Capa de riesgo
│   ├── __init__.py
│   ├── engine.py                          RiskEngine: las 6 reglas + record_trade_result + cooldown
│   ├── circuit_breaker.py                 RiskCircuitBreaker ARMED/TRIPPED async-safe, reset manual
│   └── reconciler.py                      PositionReconciler (sync_on_startup + loop periódico)
│
├── db/                                    Persistencia
│   ├── __init__.py
│   ├── schema.sql                         TimescaleDB: enums + hypertables + índices + UNIQUE client_order_id
│   └── repository.py                      DAO async sobre asyncpg (idempotente por UUID)
│
├── streaming/                             Bus Redis Streams
│   ├── __init__.py
│   ├── bus.py                             RedisBus.ensure_group / producer / consumer / DLQ
│   └── codec.py                           Envelope versionado {v, kind, ts, id, payload} con Decimal-safe
│
├── feeds/                                 Ingesta de datos de mercado
│   ├── __init__.py
│   ├── aggregator.py                      OHLCVAggregator puro (descarta quotes tardíos, multi-symbol)
│   └── market_feed.py                     MarketDataFeed: connector → aggregator → bus
│
├── strategies/                            Framework + estrategias reales
│   ├── __init__.py
│   ├── base.py                            BaseStrategy ABC + StrategyContext + StrategyState
│   ├── features.py                        Indicadores puros en Decimal: EMA, RSI, ATR, Bollinger, ADX
│   ├── momentum.py                        EMA crossover + ADX gate, stops/TP por múltiplos de ATR
│   ├── mean_reversion.py                  Bollinger touch + RSI, confidence regime-aware
│   └── registry.py                        build_enabled_strategies(settings)
│
├── execution/                             Motor de ejecución
│   ├── __init__.py
│   └── engine.py                          ExecutionEngine: signal → risk → broker → ledger, UUID idempotente
│
├── learning/                              Auto-mejora
│   ├── __init__.py
│   ├── regime.py                          RegimeDetector HMM (Gaussian) + fallback heurístico
│   ├── meta_learner.py                    RandomForestClassifier por estrategia, neutral si sklearn falta
│   └── loop.py                            LearningLoop: reentrena cada 6h, activa si OOS ≥ 55%
│
├── news/                                  RSS + sentiment
│   ├── __init__.py
│   └── feed.py                            Feedparser (o fallback regex) + VADER (o lexicón curado)
│
├── monitoring/                            Observabilidad
│   ├── __init__.py
│   ├── logging.py                         structlog JSON/console + BootLogger spec-verbatim
│   ├── metrics.py                         Prometheus exporter (no-op si falta la lib)
│   └── notifier.py                        TelegramNotifier fire-and-forget
│
├── api/                                   Dashboard HTTP
│   ├── __init__.py
│   └── app.py                             FastAPI: /health /status /positions /orders /signals /news
│                                          /metrics /ws (WebSocket broadcast) + DashboardState + WebSocketHub
│
├── scripts/
│   ├── boot_sim.py                        Smoke test offline (stub del connector, valida boot banner)
│   ├── test_fmp.py                        Prueba del modulo AI Research con FMP (sin Docker)
│   ├── check_alpaca_account.py            Verifica cuenta y keys de Alpaca Paper
│   └── manual_paper_buy.py               Compra manual en Alpaca Paper para pruebas
│
├── tests/                                 98 tests unit/integration
│   ├── __init__.py
│   ├── test_models.py                     Signal/Order/Fill/Position/Trade, P&L, cierres
│   ├── test_risk_engine.py                Las 6 reglas + cooldown + record_trade_result
│   ├── test_circuit_breaker.py            ARMED/TRIPPED, listeners, reset operador
│   ├── test_aggregator.py                 Bucket boundaries, late quotes, multi-symbol
│   ├── test_streaming_codec.py            Envelope round-trip, Decimal, unknown kind
│   ├── test_strategies.py                 Momentum crossover, MR band touch, confidence
│   ├── test_execution_engine.py           Approved, dry-run, breaker tripped, UUID unicidad
│   ├── test_ai_research.py               CatalystEngine, source policy, FMP fallback
│   ├── test_dry_run_connector.py         DryRunConnector fills, orders, positions
│   └── test_learning.py                   Regime detector, meta-learner, news sentiment
│
└── infra/                                 Infraestructura declarativa
    ├── prometheus/
    │   └── prometheus.yml                 Scrape config apuntando a apex-trader:9091
    ├── grafana/
    │   └── provisioning/
    │       ├── dashboards/
    │       │   └── dashboards.yml         Provisión de dashboards (JSON pendiente)
    │       └── datasources/
    │           └── datasources.yml        Fuente Prometheus auto-conectada
    ├── systemd/
    │   └── apex-trading.service           Unit de arranque automático en la VM
    └── cloud-init.yaml                    Bootstrap de la VM Ampere A1 (Docker + git clone + firewall)
```

---

## Resumen por capa

| Capa              | Módulos                                           | Propósito                                          |
|-------------------|---------------------------------------------------|----------------------------------------------------|
| **Ingreso**       | `connectors/`, `feeds/`                           | Hablar con brokers, convertir ticks en bars        |
| **Decisión**      | `strategies/`, `learning/`                        | Generar señales, filtrar por regime + meta-learner |
| **Control**       | `risk/`, `execution/`                             | Aplicar las 6 reglas y ejecutar órdenes            |
| **Estado**        | `db/`, `streaming/`, `models.py`                  | Persistir y mover mensajes entre procesos          |
| **Observabilidad**| `monitoring/`, `api/`                             | Logs, métricas, Telegram, dashboard FastAPI        |
| **Contexto**      | `news/`                                           | RSS + sentiment para futuros filtros               |
| **Orquestación**  | `main.py`, `scripts/`                             | Armado + smoke tests                               |
| **Calidad**       | `tests/` (81 tests)                               | Unidad + integración                               |
| **Deploy**        | `Dockerfile`, `docker-compose.yml`, `infra/`      | Empaquetado + VM setup + 24/7 en Oracle Free       |
| **Docs**          | `README.md`, `RESUMEN.md`, `DEPLOY_ORACLE.md`, `ROADMAP.md` | Quickstart, arquitectura, cloud, plan operacional |

---

## Archivos nuevos de esta iteración (deploy a nube gratuita)

- `Dockerfile` — imagen multi-arch para Ampere A1.
- `docker-compose.yml` — reescrito para producción: 5 servicios, `restart: always`, healthchecks, resource limits, bindings a `127.0.0.1` para servicios internos.
- `infra/systemd/apex-trading.service` — auto-start al bootear la VM.
- `infra/cloud-init.yaml` — bootstrap automático de Docker, firewall, clone del repo.
- `DEPLOY_ORACLE.md` — guía end-to-end.
- `.env.example` — revisado para producción (Postgres host = service DNS).
- `infra/prometheus/prometheus.yml` — target cambiado de `host.docker.internal` a `apex-trader:9091`.

---

## Estado

- **98/98 tests** pasan.
- **Boot banner** sale palabra por palabra en `scripts/boot_sim.py`.
- **Todas las dependencias opcionales degradan graceful** (Redis, Postgres, sklearn, prometheus_client, feedparser, VADER, aiohttp, FastAPI, uvicorn).
- **Listo para desplegar** en Oracle Always Free siguiendo `DEPLOY_ORACLE.md` — costo USD 0/mes indefinido mientras te mantengas en paper trading con Alpaca.
