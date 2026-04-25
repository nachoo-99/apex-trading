"""FastAPI dashboard — HTTP + WebSocket surface for operators.

The dashboard exposes:

* ``GET  /health`` — liveness.
* ``GET  /status`` — aggregated snapshot: app env, circuit breakers,
  learning status, recent news, last retrain reports.
* ``GET  /positions`` — open positions from the repo (falls back to
  broker) and the strategies' view of their own state.
* ``GET  /orders`` — most recent orders.
* ``GET  /signals`` — most recent signals.
* ``GET  /news`` — latest news items with sentiment.
* ``GET  /metrics`` — proxies to Prometheus (if enabled).
* ``WS   /ws`` — broadcasts envelopes from all configured streams as
  newline-JSON so the dashboard (or ``wscat``) can tail live.

FastAPI + uvicorn are imported lazily — the API never blocks boot even
when the libraries are missing; the orchestrator simply logs that the
API has been skipped.
"""

from api.app import DashboardState, build_app, run_dashboard

__all__ = ["DashboardState", "build_app", "run_dashboard"]
