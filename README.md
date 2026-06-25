# APEX Trading — Automated algorithmic trading system

An async Python trading system that runs strategies against a broker in
**paper-trading** mode, with a risk-first execution layer, a global circuit
breaker, and a monitoring stack. Packaged with Docker for deployment.

> 📸 _Screenshot / GIF of the dashboard or boot logs goes here._
> <!-- ![APEX dashboard](docs/dashboard.png) -->

## Tech stack

Python 3.11+ (asyncio) · Alpaca (paper trading) · Redis · TimescaleDB ·
FastAPI · Prometheus / Grafana · scikit-learn · Docker / docker-compose

## What I built

- **Event-driven core** — strategies emit signals that flow through an async
  pipeline (Redis as the event bus) into order and fill handling.
- **Risk-first execution** — a dedicated risk engine and a global circuit
  breaker sit between signals and orders: drawdown / loss limits, position
  caps, and a reconciler that syncs real broker state on startup.
- **Paper trading + dry-run** — runs against Alpaca paper trading, or a
  credential-free in-memory connector that simulates fills, so the full
  pipeline boots and runs with no broker keys.
- **Observability** — time-series storage in TimescaleDB plus a
  FastAPI + Prometheus/Grafana stack for metrics and dashboards.
- **Containerized** — multi-service `docker-compose` stack with healthchecks.

## A technical decision worth noting

Signal generation and the risk/execution layer are kept strictly separate:
strategies only produce signals, while position sizing, the circuit breaker and
broker reconciliation live in the execution path. A reconciler syncs real
broker positions **before** any signal is processed, and a kill switch can halt
the loop cleanly — so the system can be developed and dry-run safely before it
ever places a real order.

## Run it locally

```bash
git clone https://github.com/nachoo-99/apex-trading.git
cd apex-trading
cp .env.example .env        # fill in broker keys if you have them
docker compose up -d        # redis + timescaledb + prometheus + grafana
python main.py --mode dry-run   # runs with no broker keys
```

See `.env.example` in the repo for the full list of configuration variables
(broker keys, database, Redis, dashboard and notifications). All credentials
are injected via environment variables — never hardcoded.
