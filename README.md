# APEX TRADING

[![CI](https://github.com/nachoo-99/apex-trading/actions/workflows/ci.yml/badge.svg)](https://github.com/nachoo-99/apex-trading/actions/workflows/ci.yml)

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

> **Note:** `hmmlearn` (the HMM regime path) builds a C/C++ extension and is
> **not** a base dependency — it lives in the optional `ml` extra. The regime
> detector degrades to a heuristic when it is absent, so you only need it for
> the HMM path: `pip install -e ".[dev,ml]"` (requires a compiler / MSVC on
> Windows).

### Reproducible install (uv)

A fully pinned `uv.lock` is committed. To install the exact resolved
versions (recommended for CI and prod parity):

```bash
pip install uv                    # or: pipx install uv
uv sync --extra dev               # base + dev, from uv.lock (no ml/compiler)
uv run pytest -v                  # run inside the locked environment
```

`uv sync` installs **only** what the lockfile pins. Add `--extra ml` to pull
in `hmmlearn`, or `--extra backtest` for the vectorbt/matplotlib tooling.
Regenerate the lock after editing `pyproject.toml` with `uv lock`.

Expected boot sequence:

```
[INFO] Connected to Alpaca paper trading
[INFO] Risk engine initialized: max_dd=20%, max_pos=3
[INFO] Circuit breaker: ARMED
[INFO] Reconciler: positions synced (0 open)
[INFO] Awaiting market data...
```

Without any Alpaca keys, run in dry-run — a credential-free in-memory
connector (`connectors/dry_run.py`) takes over, simulating fills against a
synthetic price feed so the full boot sequence and signal pipeline still run:

```bash
DRY_RUN=1 python main.py --mode dry-run
```

The connector line becomes `Connected to Dry_Run dry-run trading`. Starting
cash and the fallback fill price are configurable via `DRY_RUN_CASH`
(default 100000) and `DRY_RUN_DEFAULT_PRICE` (default 100).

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
