"""FastAPI app factory + uvicorn runner.

The app holds a :class:`DashboardState` that the orchestrator mutates
as events happen.  The API never talks to the bus or broker directly —
it only reads the in-memory snapshot plus (optionally) the repository.
That keeps the HTTP surface isolated from trading-critical code paths.
"""

import asyncio
import json
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import structlog

from config.settings import Settings
from learning.meta_learner import MetaLearnerRegistry
from models import AccountSnapshot, Order, Position, Signal
from news.feed import NewsFeed
from risk.circuit_breaker import RiskCircuitBreaker, RiskCircuitState

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


@dataclass
class DashboardState:
    """Mutable snapshot read by the HTTP layer.

    Fields are updated by the orchestrator on every interesting event;
    the dashboard simply serialises what's here.
    """

    settings: Settings
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    account: AccountSnapshot | None = None
    positions: list[Position] = field(default_factory=list)
    recent_orders: deque[Order] = field(default_factory=lambda: deque(maxlen=50))
    recent_signals: deque[Signal] = field(default_factory=lambda: deque(maxlen=100))
    circuit_breaker: RiskCircuitBreaker | None = None
    news_feed: NewsFeed | None = None
    learners: MetaLearnerRegistry | None = None
    connector_state: str = "unknown"
    last_retrain: dict[str, dict[str, Any]] = field(default_factory=dict)
    catalyst_reports: dict[str, Any] = field(default_factory=dict)
    conviction_scores: dict[str, Any] = field(default_factory=dict)

    def record_signal(self, signal: Signal) -> None:
        self.recent_signals.append(signal)

    def record_order(self, order: Order) -> None:
        self.recent_orders.append(order)

    def record_catalyst_report(self, report: Any) -> None:
        self.catalyst_reports[report.symbol] = report

    def record_conviction(self, symbol: str, result: Any) -> None:
        self.conviction_scores[symbol] = result

    def update_account(self, snapshot: AccountSnapshot | None) -> None:
        self.account = snapshot

    def update_positions(self, positions: Iterable[Position]) -> None:
        self.positions = list(positions)

    # ---- serialisers ---------------------------------------------------

    def status_payload(self) -> dict[str, Any]:
        uptime = (datetime.now(UTC) - self.started_at).total_seconds()
        cb_state = (
            self.circuit_breaker.state.value
            if self.circuit_breaker is not None
            else RiskCircuitState.ARMED.value
        )
        learners_payload: dict[str, Any] = {}
        if self.learners is not None:
            for learner in self.learners.all():
                learners_payload[learner.strategy_id] = {
                    "active": learner.is_active,
                    "version": learner.version,
                    "accuracy": learner.accuracy,
                }
        return {
            "env": self.settings.app.env,
            "uptime_seconds": int(uptime),
            "connector": self.connector_state,
            "circuit_breaker": cb_state,
            "account": self._account_dict(),
            "positions_open": len(self.positions),
            "learners": learners_payload,
            "news_latest": (
                [n.as_payload() for n in self.news_feed.latest(5)]
                if self.news_feed is not None
                else []
            ),
            "last_retrain": self.last_retrain,
        }

    def _account_dict(self) -> dict[str, Any] | None:
        if self.account is None:
            return None
        return {
            "equity": str(self.account.equity),
            "cash": str(self.account.cash),
            "buying_power": str(self.account.buying_power),
            "as_of": self.account.as_of.isoformat() if self.account.as_of else None,
        }


# ---------------------------------------------------------------------------
# WebSocket hub
# ---------------------------------------------------------------------------


class WebSocketHub:
    """Fan-out for live envelope broadcast."""

    def __init__(self) -> None:
        self._peers: set[Any] = set()
        self._lock = asyncio.Lock()

    async def register(self, ws: Any) -> None:
        async with self._lock:
            self._peers.add(ws)

    async def unregister(self, ws: Any) -> None:
        async with self._lock:
            self._peers.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self._peers:
            return
        frame = json.dumps(payload, default=str)
        async with self._lock:
            dead = []
            for ws in self._peers:
                try:
                    await ws.send_text(frame)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self._peers.discard(ws)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def build_app(
    state: DashboardState,
    hub: WebSocketHub | None = None,
    *,
    auth_token: str | None = None,
) -> Any:
    """Return a FastAPI app bound to ``state`` and the WS ``hub``.

    When ``auth_token`` is a non-empty string, every sensitive endpoint
    (everything except ``/`` and ``/health``) requires a matching
    ``Authorization: Bearer <token>`` header; WebSocket clients must send
    the same token via the ``token`` query parameter. Empty/None disables
    auth — only safe when the dashboard is bound to loopback.

    Raises ``RuntimeError`` if FastAPI is not importable — callers
    should catch it and log "dashboard disabled".
    """
    try:
        from fastapi import (  # type: ignore[import-not-found]
            Depends,
            FastAPI,
            HTTPException,
            Request,
            WebSocket,
            WebSocketDisconnect,
        )
        from fastapi import (
            status as http_status,
        )
        from fastapi.responses import (  # type: ignore[import-not-found]
            JSONResponse,
            PlainTextResponse,
        )
    except Exception as exc:
        raise RuntimeError(f"fastapi unavailable: {exc}") from exc

    hub = hub or WebSocketHub()
    app = FastAPI(title="APEX TRADING", version="2.0")
    app.state.apex = state
    app.state.hub = hub
    app.state.auth_token = auth_token or ""

    def _require_bearer(request: Request) -> None:
        expected = app.state.auth_token
        if not expected:
            return
        header = request.headers.get("authorization", "")
        prefix = "bearer "
        if not header.lower().startswith(prefix):
            raise HTTPException(
                status_code=http_status.HTTP_401_UNAUTHORIZED,
                detail="missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        supplied = header[len(prefix):].strip()
        if not _constant_time_equal(supplied, expected):
            raise HTTPException(
                status_code=http_status.HTTP_401_UNAUTHORIZED,
                detail="invalid bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    auth_dep = [Depends(_require_bearer)]

    @app.get("/health")
    async def health() -> dict[str, Any]:
        # /health stays open so container orchestrators and load balancers
        # can probe it without holding the auth token.
        return {"status": "ok", "uptime_seconds": state.status_payload()["uptime_seconds"]}

    @app.get("/status", dependencies=auth_dep)
    async def status(request: Request) -> Any:
        try:
            dashboard_state = request.app.state.apex
            return JSONResponse(dashboard_state.status_payload())
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("api.status.failed", error=str(exc))
            return JSONResponse(
                {"detail": "status unavailable"},
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    @app.get("/positions", dependencies=auth_dep)
    async def positions() -> list[dict[str, Any]]:
        return [_position_dict(p) for p in state.positions]

    @app.get("/orders", dependencies=auth_dep)
    async def orders() -> list[dict[str, Any]]:
        return [_order_dict(o) for o in list(state.recent_orders)[-50:]]

    @app.get("/signals", dependencies=auth_dep)
    async def signals() -> list[dict[str, Any]]:
        return [_signal_dict(s) for s in list(state.recent_signals)[-50:]]

    @app.get("/news", dependencies=auth_dep)
    async def news() -> list[dict[str, Any]]:
        if state.news_feed is None:
            return []
        return [n.as_payload() for n in state.news_feed.latest(20)]

    @app.get("/metrics", dependencies=auth_dep)
    async def metrics_endpoint() -> Any:
        try:
            from prometheus_client import (  # type: ignore[import-not-found]
                CONTENT_TYPE_LATEST,
                generate_latest,
            )
        except Exception:
            return PlainTextResponse(
                "# prometheus_client missing\n", status_code=503
            )
        return PlainTextResponse(generate_latest().decode("utf-8"), media_type=CONTENT_TYPE_LATEST)

    @app.get("/catalyst", dependencies=auth_dep)
    async def catalyst_all() -> list[dict[str, Any]]:
        reports = list(state.catalyst_reports.values())
        reports.sort(key=lambda r: r.analysis.catalyst_score, reverse=True)
        return [r.as_dict() for r in reports]

    @app.get("/catalyst/{symbol}", dependencies=auth_dep)
    async def catalyst_symbol(symbol: str) -> Any:
        report = state.catalyst_reports.get(symbol.upper())
        if report is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"no catalyst report for {symbol.upper()} yet",
            )
        return JSONResponse(report.as_dict())

    @app.get("/conviction", dependencies=auth_dep)
    async def conviction_all() -> list[dict[str, Any]]:
        """TradingAgents multi-agent conviction scores (passive mode — observability only)."""
        results = list(state.conviction_scores.values())
        results.sort(key=lambda r: r.score, reverse=True)
        return [r.as_dict() for r in results]

    @app.get("/conviction/{symbol}", dependencies=auth_dep)
    async def conviction_symbol(symbol: str) -> Any:
        result = state.conviction_scores.get(symbol.upper())
        if result is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"no conviction score for {symbol.upper()} yet — TradingAgents runs pre-market",
            )
        return JSONResponse(result.as_dict())

    @app.post("/breaker/reset", dependencies=auth_dep)
    async def breaker_reset(request: Request) -> JSONResponse:
        """Manually re-arm the risk circuit breaker.

        Requires ``{"operator": "<name>"}`` in the JSON body.  The caller's
        identifier is written to the audit log so every manual reset is
        traceable.
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        operator = (body.get("operator") or "api").strip()[:64] or "api"
        cb: Any = request.app.state.apex.circuit_breaker
        if cb is None:
            return JSONResponse(
                {"detail": "circuit breaker not initialised"},
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        await cb.reset(operator=operator)
        # Keep Prometheus in sync — the trip listener sets this to 2 but
        # a manual reset via API never fired the listener path.
        try:
            from monitoring.metrics import metrics as _metrics
            _metrics.circuit_breaker.labels(layer="risk").set(0)
        except Exception:
            pass
        return JSONResponse({"status": "armed", "reset_by": operator})

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        expected = app.state.auth_token
        if expected:
            supplied = ws.query_params.get("token", "")
            if not _constant_time_equal(supplied, expected):
                # 1008 = policy violation.
                await ws.close(code=1008)
                return
        await ws.accept()
        await hub.register(ws)
        try:
            # Send the current status snapshot on connect so the UI has
            # something to render immediately.
            await ws.send_text(json.dumps({"type": "status", "data": state.status_payload()}, default=str))
            while True:
                # Keep the connection alive; all outbound data comes via broadcast.
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("api.ws.failed", error=str(exc))
        finally:
            await hub.unregister(ws)

    @app.get("/")
    async def index() -> JSONResponse:
        return JSONResponse(
            {
                "service": "APEX TRADING",
                "auth_required": bool(app.state.auth_token),
                "endpoints": [
                    "/health",
                    "/status",
                    "/positions",
                    "/orders",
                    "/signals",
                    "/news",
                    "/catalyst",
                    "/catalyst/{symbol}",
                    "/metrics",
                    "/ws",
                    "POST /breaker/reset",
                ],
            }
        )

    return app


def _constant_time_equal(a: str, b: str) -> bool:
    """Constant-time string comparison. Avoids leaking length information
    via timing side-channels during token checks."""
    import hmac

    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


# ---------------------------------------------------------------------------
# Uvicorn runner
# ---------------------------------------------------------------------------


async def run_dashboard(
    state: DashboardState,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    hub: WebSocketHub | None = None,
    auth_token: str | None = None,
) -> tuple[Any, asyncio.Task[Any]] | None:
    """Start uvicorn in-process. Returns (server, task) or None when
    FastAPI/uvicorn are unavailable.

    Default host is ``127.0.0.1`` — public exposure is opt-in via settings.
    When ``auth_token`` is empty/None AND host is non-loopback, we warn
    loudly because that means the dashboard is open to the world.
    """
    try:
        app = build_app(state, hub=hub, auth_token=auth_token)
    except RuntimeError as exc:
        logger.warning("api.disabled", reason=str(exc))
        return None
    try:
        import uvicorn  # type: ignore[import-not-found]
    except Exception as exc:
        logger.warning("api.uvicorn_unavailable", error=str(exc))
        return None

    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    if not auth_token and not is_loopback:
        raise RuntimeError(
            f"refusing to bind dashboard to {host}:{port} without APEX_DASHBOARD_TOKEN — "
            "set the token or bind to 127.0.0.1"
        )

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(), name="api.server")
    logger.info(
        "api.started",
        host=host,
        port=port,
        auth="bearer" if auth_token else "none",
    )
    return server, task


# ---------------------------------------------------------------------------
# Serialisers
# ---------------------------------------------------------------------------


def _order_dict(o: Order) -> dict[str, Any]:
    return {
        "client_order_id": str(o.client_order_id),
        "broker_order_id": o.broker_order_id,
        "symbol": o.symbol,
        "side": o.side.value,
        "order_type": o.order_type.value,
        "quantity": str(o.quantity),
        "status": o.status.value,
        "submitted_at": o.submitted_at.isoformat() if o.submitted_at else None,
    }


def _signal_dict(s: Signal) -> dict[str, Any]:
    return {
        "id": str(s.id),
        "strategy_id": s.strategy_id,
        "symbol": s.symbol,
        "action": s.action.value,
        "confidence": s.confidence,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


def _position_dict(p: Position) -> dict[str, Any]:
    return {
        "symbol": p.symbol,
        "side": p.side.value if p.side else None,
        "quantity": str(p.quantity),
        "average_price": str(p.average_price),
        "unrealized_pnl": str(p.unrealized_pnl) if p.unrealized_pnl is not None else None,
    }
