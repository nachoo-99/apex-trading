# APEX TRADING

Self-improving automated trading system. Async-first Python 3.11+,
Redis Streams as the event bus, TimescaleDB for time-series storage,
FastAPI + Grafana for observability, scikit-learn for the learning loop.

## Phase 1 — what's in this cut

| Module               | File(s)                                          | Status         |
| -------------------- | ------------------------------------------------ | -------------- |
| Infra                | `docker-compose.yml`, `infra/`                   | Redis + TSDB + Prometheus + Grafana |
| Packaging            | `pyproject.toml`                                 | All deps (incl. Phase 2–4)          |
| Config               | `config/settings.py`, `config/settings.yaml`     | pydantic-settings, YAML-driven      |
| Domain models        | `models.py`                                      | Signal, Order, Fill, Position, Trade |
| Connectors           | `connectors/base.py`, `connectors/alpaca.py`     | ABC + Alpaca paper + stubs          |
| Risk                 | `risk/engine.py`, `risk/circuit_breaker.py`, `risk/reconciler.py` | 6 rules + CB + startup sync |
| DB                   | `db/schema.sql`, `db/repository.py`              | Hypertables + asyncpg pool          |
| Monitoring           | `monitoring/logging.py`                          | structlog (human/JSON modes)        |
| Orchestrator         | `main.py`                                        | Boot sequence + kill switch         |
| Tests                | `tests/test_models.py`, `tests/test_risk_engine.py`, `tests/test_circuit_breaker.py` | |

## Quickstart

```bash
cp .env.example .env              # fill in creds if you have them
docker compose up -d              # redis + timescaledb + prometheus + grafana
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
python main.py --mode paper
```

Expected boot sequence:

```
[INFO] Connected to Alpaca paper trading
[INFO] Risk engine initialized: max_dd=20%, max_pos=3
[INFO] Circuit breaker: ARMED
[INFO] Reconciler: positions synced (0 open)
[INFO] Awaiting market data...
```

Without real Alpaca keys, set `DRY_RUN=1` in `.env` — a stub connector takes
over so the full boot sequence still runs (the log line becomes
`Connected to Alpaca paper trading (dry-run)`).

## Non-negotiables (fault tolerance)

1. No silent failures. Every exception is logged with full context; a
   module-level failure pauses the bot.
2. Startup recovery. The reconciler syncs real broker positions into the
   local state **before** any signal is processed.
3. Order idempotency. Every `Order` carries a UUID `client_order_id`; we
   verify the broker doesn't already have it before submitting.
4. Global circuit breaker. Trips on drawdown / consecutive losses /
   reconciler drift. Manual reset only.
5. Degraded modes. Redis down → poll broker directly. DB down → local log
   file, resync on recovery.
6. Kill switch. `KILL_SWITCH=1` (env or API) halts the main loop cleanly.

## Roadmap

| Phase | Scope |
| ----- | ----- |
| 1 (this) | Skeleton + Alpaca paper + risk + CB + DB + orchestrator + tests |
| 2 | Data ingestion, strategies (mean reversion first), execution engine, Prometheus metrics |
| 3 | Learning loop (feature engineer, trainer, drift detector, regime detector), FastAPI dashboard + WebSocket, periodic reconciler |
| 4 | Binance connector, momentum strategy, Telegram notifications, live Grafana dashboards, drift detector wired to auto-rollback |
