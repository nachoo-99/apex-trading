"""APEX TRADING entry point — Phase 2 orchestrator.

Boot sequence (kept spec-verbatim for ``grep``-friendly logs)::

    [INFO] Connected to Alpaca paper trading
    [INFO] Risk engine initialized: max_dd=20%, max_pos=3
    [INFO] Circuit breaker: ARMED
    [INFO] Reconciler: positions synced (0 open)
    [INFO] Awaiting market data...

Phase 2 adds Redis Streams, strategies, execution engine, self-learning,
news feed, Telegram notifier, Prometheus exporter and the FastAPI
dashboard. Every subsystem is wired here and every subsystem degrades
gracefully — if Redis is down we still boot (strategies just don't
publish), if Postgres is down we still run (repo calls become no-ops),
if FastAPI isn't installed we skip the dashboard. This is how we honour
fault-tolerance rule 6: no optional subsystem may abort the trader.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
from typing import TYPE_CHECKING, Any

import structlog

from ai_research.catalyst_engine import CatalystEngine
from ai_research.signal_filter import SignalFilter
from api import DashboardState, run_dashboard
from api.app import WebSocketHub
from config import Settings, get_settings
from connectors import BrokerConnector, ConnectorError, build_connector
from connectors.dry_run import DryRunConnector
from execution import ExecutionEngine
from feeds import MarketDataFeed, OHLCVAggregator  # noqa: F401  (re-export proof)
from feeds.aggregator import Bar
from learning import LearningLoop, MetaLearnerRegistry, RegimeDetector
from models import AccountSnapshot, Order, Signal
from monitoring import BootLogger, PerformanceTracker, TelegramNotifier, configure_logging, metrics, start_http_server
from news import NewsFeed
from risk import PositionReconciler, RiskEngine
from risk.circuit_breaker import RiskTripReason, get_circuit_breaker
from strategies import build_enabled_strategies
from streaming import RedisBus, build_bus
from streaming.bus import BusError

if TYPE_CHECKING:
    from types import FrameType

logger = structlog.get_logger("apex.main")


# ---------------------------------------------------------------------------
# Arg parsing
# ---------------------------------------------------------------------------


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="apex",
        description="APEX Trading — autonomous multi-broker trading engine.",
    )
    parser.add_argument(
        "--mode",
        choices=("paper", "live", "dry-run"),
        default="paper",
    )
    parser.add_argument("--config", default=None)
    parser.add_argument(
        "--no-api",
        action="store_true",
        help="Disable the FastAPI dashboard even when available.",
    )
    parser.add_argument(
        "--no-bus",
        action="store_true",
        help="Skip Redis bus setup — useful for fully offline boot tests.",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()

    def _handler(sig: int, _: FrameType | None = None) -> None:
        logger.warning("signal.received", signal=signal.Signals(sig).name)
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handler, sig, None)
        except NotImplementedError:
            signal.signal(sig, _handler)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Subsystem assembly helpers
# ---------------------------------------------------------------------------


async def _maybe_build_bus(settings: Settings, enable: bool) -> RedisBus | None:
    if not enable:
        logger.info("bus.disabled_cli")
        return None
    try:
        return await build_bus(settings.redis)
    except BusError as exc:
        logger.warning("bus.unavailable", error=str(exc))
        return None


async def _ensure_stream_groups(bus: RedisBus | None, settings: Settings) -> None:
    if bus is None:
        return
    cfg = settings.redis.streams
    for stream in (cfg.market_data, cfg.signals, cfg.orders, cfg.fills, cfg.news):
        with contextlib.suppress(Exception):
            await bus.ensure_group(stream)


async def _maybe_build_repo(settings: Settings) -> Any | None:
    """Try to build a Postgres pool + Repository; return None on failure."""
    try:
        import asyncpg  # type: ignore[import-not-found]

        from db.repository import Repository
    except Exception as exc:
        logger.info("repo.unavailable", error=str(exc))
        return None
    cfg = settings.postgres
    try:
        pool = await asyncpg.create_pool(
            host=cfg.host,
            port=cfg.port,
            user=cfg.user,
            password=cfg.password.get_secret_value(),
            database=cfg.db,
            min_size=cfg.pool_min,
            max_size=cfg.pool_max,
            command_timeout=cfg.statement_timeout_ms / 1000,
        )
    except Exception as exc:
        logger.info("repo.connect_failed", error=str(exc))
        return None
    logger.info("repo.connected", db=cfg.db, host=cfg.host)
    return Repository(pool)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


async def run(settings: Settings, args: argparse.Namespace) -> int:
    configure_logging(settings.app)
    logger.info(
        "apex.launching",
        env=settings.app.env,
        mode=args.mode,
        dry_run=settings.dry_run,
        kill_switch=settings.kill_switch,
    )

    if settings.kill_switch:
        logger.error("apex.kill_switch_active")
        print("[ERROR] KILL SWITCH is enabled — aborting boot.", flush=True)
        return 2

    # -- Broker connect ----------------------------------------------------
    connector: BrokerConnector = build_connector(settings, mode=args.mode)
    try:
        await connector.connect()
    except ConnectorError as exc:
        logger.error("apex.connect_failed", error=str(exc))
        print(f"[ERROR] Could not connect to broker: {exc}", flush=True)
        return 3
    BootLogger.connected(connector.name, _banner_mode(settings, args.mode))

    # -- Risk engine + circuit breaker ------------------------------------
    breaker = get_circuit_breaker()
    engine = RiskEngine(
        settings.risk, breaker=breaker, quantity_decimals=connector.quantity_decimals
    )
    BootLogger.risk_initialized(
        max_dd_pct=float(settings.risk.rules.max_drawdown_pct),
        max_positions=settings.risk.rules.max_open_positions,
    )
    BootLogger.breaker_armed()
    metrics.circuit_breaker.labels(layer="risk").set(0)

    # -- Repo + reconciler -------------------------------------------------
    repo = await _maybe_build_repo(settings)
    if repo is not None and isinstance(connector, DryRunConnector):
        # The simulator lives in memory. Rebuild it before the reconciler runs,
        # or the empty book would wipe the stored positions.
        await connector.restore(await repo.get_simulated_fills())
    reconciler = PositionReconciler(
        connector,
        ledger=repo,
        interval_seconds=settings.monitoring.reconciler_interval_seconds,
        drift_alert_usd=settings.risk.circuit_breaker.drift_alert_usd,
        breaker=breaker,
    )
    report = await reconciler.sync_on_startup()
    matched = int(report.details.get("matched", "0"))
    open_count = len(report.only_in_broker) + matched
    BootLogger.reconciler_synced(open_count)
    metrics.positions_open.set(open_count)

    # -- Bus + streams -----------------------------------------------------
    bus = await _maybe_build_bus(settings, enable=not args.no_bus)
    await _ensure_stream_groups(bus, settings)
    streams_cfg = settings.redis.streams
    producers = {
        "market_data": bus.producer(streams_cfg.market_data) if bus else None,
        "signals": bus.producer(streams_cfg.signals) if bus else None,
        "orders": bus.producer(streams_cfg.orders) if bus else None,
        "fills": bus.producer(streams_cfg.fills) if bus else None,
        "news": bus.producer(streams_cfg.news) if bus else None,
    }

    # -- Strategies --------------------------------------------------------
    strategies = build_enabled_strategies(settings)
    logger.info(
        "strategies.enabled",
        names=[s.context.strategy_id for s in strategies],
    )

    # -- Learning ----------------------------------------------------------
    regime_detector = RegimeDetector(settings.learning)
    learners = MetaLearnerRegistry()
    for strat in strategies:
        learners.ensure(
            strat.context.strategy_id,
            min_samples=settings.learning.min_training_samples,
            holdout_pct=float(settings.learning.holdout_pct),
            accept_threshold=float(settings.learning.oos_accuracy_threshold),
            approve_threshold=float(settings.learning.oos_accuracy_threshold),
        )
    learning_loop = LearningLoop(
        cfg=settings.learning,
        registry=learners,
        repo=repo,
        strategy_ids=[s.context.strategy_id for s in strategies],
    )
    await learning_loop.start()

    # -- Signal filter (LLM per ENTER signal — Anthropic or Groq free tier) --
    # Provider selection is explicit: set SIGNAL_FILTER_PROVIDER to the one
    # whose key you have. No silent cross-provider fallbacks (they use different
    # API formats and different model namespaces).
    signal_filter: SignalFilter | None = None
    if settings.ai_research.signal_filter_enabled:
        provider = settings.ai_research.signal_filter_provider
        if provider == "openai":
            filter_key = settings.ai_research.groq_api_key.get_secret_value()
            missing_hint = "GROQ_API_KEY"
        else:
            filter_key = settings.ai_research.anthropic_api_key.get_secret_value()
            missing_hint = "ANTHROPIC_API_KEY"

        if filter_key:
            signal_filter = SignalFilter(
                api_key=filter_key,
                provider=provider,  # type: ignore[arg-type]
                model=settings.ai_research.signal_filter_model,
                base_url=settings.ai_research.signal_filter_base_url,
                timeout_seconds=settings.ai_research.signal_filter_timeout_seconds,
                get_catalyst_context=lambda sym: _get_catalyst_context(sym, dash_state),
            )
            logger.info(
                "signal_filter.enabled",
                provider=provider,
                model=settings.ai_research.signal_filter_model,
            )
        else:
            logger.warning(
                "signal_filter.disabled",
                reason=f"SIGNAL_FILTER_PROVIDER={provider} but {missing_hint} is not set",
            )
    else:
        logger.info("signal_filter.disabled", reason="SIGNAL_FILTER_ENABLED=false")

    # -- Execution engine --------------------------------------------------
    exec_engine = ExecutionEngine(
        connector=connector,
        risk_engine=engine,
        strategies=strategies,
        orders_producer=producers["orders"],
        signals_producer=producers["signals"],
        repo=repo,
        regime_provider=regime_detector,
        signal_filter=signal_filter,
        dry_run=settings.dry_run or args.mode == "dry-run",
        account_cache_ttl_seconds=settings.monitoring.account_cache_ttl_seconds,
    )

    # Open trades must be known before any recovered fill is matched to them.
    await exec_engine.load_open_trades()

    # Replay PENDING orders left over from a prior crash — must run after
    # the execution engine is built but before we accept new signals.
    try:
        healed = await exec_engine.resync_orders_on_startup()
        if healed:
            logger.warning("apex.orders_resynced", healed=healed)
    except Exception as exc:
        logger.error("apex.orders_resync_failed", error=str(exc))

    # Seed strategy position state from live broker positions. Without this,
    # strategies restart with empty state (all is_flat) and never emit EXIT
    # signals for positions that survived the restart.
    try:
        seeded = await exec_engine.seed_strategy_state_from_broker()
        if seeded:
            logger.info("apex.strategy_state_seeded", positions=seeded)
    except Exception as exc:
        logger.error("apex.strategy_state_seed_failed", error=str(exc))

    # -- Strategy warm-up: seed feature windows with historical bars ------
    # Without this, Bollinger/RSI need 20+ live bars before any signal fires
    # (≈20 min after open). Seeding from the last trading day lets the strategy
    # start evaluating signals on the very first bar Monday morning.
    # The regime detector gets the same bars, so it doesn't open as "unknown".
    warmup_symbols = list({s for strat in strategies for s in strat.symbols})
    for sym in warmup_symbols:
        try:
            hist_bars = await connector.get_historical_bars(sym, limit=80)
            if hist_bars:
                for strat in strategies:
                    if sym in strat.symbols:
                        strat.features.seed(sym, hist_bars)
                for hist_bar in hist_bars:
                    regime_detector.observe_bar(hist_bar)
                logger.info(
                    "apex.warmup_seeded", symbol=sym, bars=len(hist_bars),
                    regime=regime_detector.regime_for(sym).value,
                )
        except Exception as exc:
            logger.warning("apex.warmup_failed", symbol=sym, error=str(exc))

    # -- Dashboard state (needs execution + learning + news handles) ------
    dash_state = DashboardState(
        settings=settings,
        circuit_breaker=breaker,
        learners=learners,
        connector_state=connector.name,
    )
    hub = WebSocketHub()

    # -- News feed ---------------------------------------------------------
    news_feed = NewsFeed(
        producer=producers["news"],
        symbols=settings.data_feeds.symbols,
        alpaca_api_key=settings.alpaca_api_key.get_secret_value(),
        alpaca_api_secret=settings.alpaca_api_secret.get_secret_value(),
    )
    dash_state.news_feed = news_feed
    await news_feed.start()

    # -- Notifier ----------------------------------------------------------
    notifier = TelegramNotifier(settings.notifications)

    def _on_breaker_trip(event: Any) -> None:
        metrics.circuit_breaker.labels(layer="risk").set(2)
        if settings.notifications.alerts.on_circuit_breaker:
            notifier.fire_and_forget(
                f"APEX circuit breaker TRIPPED: {event.reason} — {event.message}",
                critical=True,
            )

    breaker.on_trip(_on_breaker_trip)

    def _on_retrain(report: Any) -> None:
        dash_state.last_retrain[report.strategy_id] = {
            "accuracy": report.accuracy,
            "samples": report.samples,
            "activated": report.activated,
            "version": report.version,
        }
        if report.accuracy is not None:
            metrics.learning_accuracy.labels(strategy=report.strategy_id).set(
                report.accuracy
            )
        if (
            settings.notifications.alerts.on_model_degradation
            and report.accuracy is not None
            and report.accuracy < float(settings.learning.oos_accuracy_threshold)
        ):
            notifier.fire_and_forget(
                f"model degraded: {report.strategy_id} OOS={report.accuracy:.3f}",
            )

    learning_loop.add_listener(_on_retrain)

    # -- Market data feed --------------------------------------------------
    feed_task: asyncio.Task[None] | None = None
    feed: MarketDataFeed | None = None
    if producers["market_data"] is not None:
        feed = MarketDataFeed(
            connector,
            settings.data_feeds.symbols,
            producers["market_data"],
            bucket_seconds=60,
            persister=repo,
        )
        feed_task = feed.start()

    # -- Connector heartbeat + reconciler ---------------------------------
    connector.start_heartbeat()
    reconciler.start()

    # -- Metrics HTTP ------------------------------------------------------
    start_http_server(settings.monitoring.prometheus_port)
    strategy_ids = [s.context.strategy_id for s in strategies]
    metrics.initialize_labels(strategy_ids)

    # -- Performance tracker (Sharpe, win rate, R:R, expected value) ------
    perf_tracker = PerformanceTracker(
        repo=repo,
        regime_detector=regime_detector,
        strategy_ids=strategy_ids,
        interval_seconds=300,
    )
    await perf_tracker.start()

    # -- Dashboard ---------------------------------------------------------
    dashboard: tuple[Any, asyncio.Task[Any]] | None = None
    if not args.no_api:
        # Environment override > settings so operators can rotate the token
        # without redeploying: `APEX_DASHBOARD_TOKEN=... docker compose restart`.
        env_token = os.environ.get("APEX_DASHBOARD_TOKEN", "").strip()
        configured_token = settings.monitoring.dashboard_token.get_secret_value()
        dashboard_token = env_token or configured_token
        env_host = os.environ.get("APEX_DASHBOARD_HOST", "").strip()
        dashboard_host = env_host or settings.monitoring.dashboard_host
        try:
            dashboard = await run_dashboard(
                dash_state,
                host=dashboard_host,
                port=settings.monitoring.dashboard_port,
                hub=hub,
                auth_token=dashboard_token,
            )
        except RuntimeError as exc:
            logger.error("api.start_failed", error=str(exc))
            print(f"[ERROR] Dashboard: {exc}", flush=True)
            return 3

    # -- TradingAgents pre-market multi-agent scan (passive mode) ---------
    ta_task: asyncio.Task[None] | None = None
    if (
        settings.ai_research.tradingagents_enabled
        and settings.ai_research.anthropic_api_key.get_secret_value()
    ):
        from ai_research.tradingagents_client import TradingAgentsClient
        ta_client = TradingAgentsClient(
            anthropic_api_key=settings.ai_research.anthropic_api_key.get_secret_value(),
            deep_model=settings.ai_research.tradingagents_deep_model,
            quick_model=settings.ai_research.tradingagents_quick_model,
            timeout_seconds=settings.ai_research.tradingagents_timeout_seconds,
        )
        if ta_client.available:
            ta_task = asyncio.create_task(
                _run_tradingagents_loop(ta_client, settings.data_feeds.symbols, dash_state),
                name="tradingagents.loop",
            )
            logger.info("tradingagents.loop.started", symbols=settings.data_feeds.symbols)
        else:
            logger.info("tradingagents.loop.skipped", reason="package not installed")
    else:
        logger.info(
            "tradingagents.disabled",
            reason="TRADINGAGENTS_ENABLED=false or ANTHROPIC_API_KEY missing",
        )

    # -- Catalyst research (FMP + optional OpenAI) ------------------------
    catalyst_task: asyncio.Task[None] | None = None
    if settings.ai_research.enabled and settings.ai_research.fmp_api_key.get_secret_value():
        catalyst_engine = CatalystEngine(settings)
        catalyst_task = asyncio.create_task(
            _run_catalyst_loop(
                catalyst_engine,
                settings.data_feeds.symbols,
                dash_state,
            ),
            name="catalyst.loop",
        )
        logger.info("catalyst.started", symbols=settings.data_feeds.symbols)
    else:
        logger.info("catalyst.disabled", reason="AI_RESEARCH_ENABLED=false or FMP_API_KEY missing")

    # -- Order fill poller ------------------------------------------------
    fill_poll_task = asyncio.create_task(
        _run_order_fill_poller(exec_engine, interval_seconds=10),
        name="order.fill_poller",
    )

    # -- Bar pump: bus → execution engine ---------------------------------
    bar_task: asyncio.Task[None] | None = None
    if bus is not None:
        bar_task = asyncio.create_task(
            _drain_bars_into_execution(
                bus=bus,
                stream=streams_cfg.market_data,
                consumer_name="apex-exec",
                exec_engine=exec_engine,
                dash_state=dash_state,
                hub=hub,
                notifier=notifier,
                perf_tracker=perf_tracker,
            ),
            name="exec.bar_pump",
        )

    # -- Account snapshot refresh -----------------------------------------
    snapshot_task = asyncio.create_task(
        _refresh_account(connector, dash_state, hub),
        name="account.snapshot",
    )

    BootLogger.awaiting_market_data()

    stop_event = asyncio.Event()
    _install_signal_handlers(stop_event)

    exit_code = 0
    try:
        await stop_event.wait()
    except asyncio.CancelledError:
        pass
    finally:
        logger.info("apex.shutting_down")
        for task in (fill_poll_task, bar_task, snapshot_task, feed_task, catalyst_task, ta_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if feed is not None:
            await feed.stop()
        await perf_tracker.stop()
        await learning_loop.stop()
        await news_feed.stop()
        if dashboard is not None:
            server, task = dashboard
            server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=5)
        if signal_filter is not None:
            await signal_filter.aclose()
        await reconciler.stop()
        await connector.stop_heartbeat()
        await connector.disconnect()
        if breaker.is_tripped and breaker.last_event is not None:
            logger.error(
                "apex.exit_with_tripped_breaker",
                reason=str(breaker.last_event.reason),
            )
            if breaker.last_event.reason != RiskTripReason.KILL_SWITCH:
                exit_code = 4
    _ = exec_engine  # silence unused warning in minimal boot paths
    return exit_code


# ---------------------------------------------------------------------------
# Bar pump + account snapshot
# ---------------------------------------------------------------------------


async def _drain_bars_into_execution(
    *,
    bus: RedisBus,
    stream: str,
    consumer_name: str,
    exec_engine: ExecutionEngine,
    dash_state: DashboardState,
    hub: WebSocketHub,
    notifier: TelegramNotifier,
    perf_tracker: PerformanceTracker | None = None,
) -> None:
    """Consume market_data envelopes and feed them to the execution engine."""
    await bus.ensure_group(stream)
    consumer = bus.consumer(stream, consumer_name=consumer_name)

    async def handler(envelope: Any) -> None:
        try:
            payload = envelope.envelope.payload
            bar = _payload_to_bar(payload)
        except Exception as exc:
            logger.warning("exec.bar_pump.decode_failed", error=str(exc))
            return
        results = await exec_engine.on_bar(bar)
        if perf_tracker is not None:
            perf_tracker.update_regime(bar.symbol)
        for res in results:
            dash_state.record_signal(res.signal)
            metrics.signals_emitted.labels(
                strategy=res.signal.strategy_id, action=res.signal.action.value
            ).inc()
            await hub.broadcast(
                {
                    "type": "signal",
                    "symbol": res.signal.symbol,
                    "action": res.signal.action.value,
                    "approved": res.approved,
                    "rejected": res.rejected,
                    "reason": res.reason,
                }
            )
            if res.order is not None:
                dash_state.record_order(res.order)
                metrics.orders_submitted.labels(status=res.order.status.value).inc()
                await hub.broadcast(
                    {
                        "type": "order",
                        "client_order_id": str(res.order.client_order_id),
                        "symbol": res.order.symbol,
                        "side": res.order.side.value,
                        "quantity": str(res.order.quantity),
                        "status": res.order.status.value,
                    }
                )
            if res.rejected and res.rejections:
                metrics.risk_rejections.labels(
                    rule=res.rejections[0].rule or "unknown"
                ).inc()

    try:
        await consumer.run(handler)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("exec.bar_pump.crashed", error=str(exc))


async def _refresh_account(
    connector: BrokerConnector,
    dash_state: DashboardState,
    hub: WebSocketHub,
) -> None:
    while True:
        try:
            snap = await connector.get_equity()
            dash_state.update_account(snap)
            _publish_equity_gauge(snap)
            await hub.broadcast(
                {
                    "type": "equity",
                    "equity": str(snap.equity),
                    "cash": str(snap.cash),
                }
            )
        except ConnectorError as exc:
            logger.warning("account.refresh_failed", error=str(exc))
        except Exception as exc:
            logger.warning("account.refresh_crashed", error=str(exc))
        await asyncio.sleep(30)


def _publish_equity_gauge(snap: AccountSnapshot) -> None:
    with contextlib.suppress(Exception):
        metrics.equity.set(float(snap.equity))


# ---------------------------------------------------------------------------
# Bar envelope decoder
# ---------------------------------------------------------------------------


def _payload_to_bar(payload: Any) -> Bar:
    """Convert the ``raw`` market_data payload back into a :class:`Bar`."""
    from datetime import datetime
    from decimal import Decimal

    return Bar(
        symbol=payload["symbol"],
        open=Decimal(str(payload["open"])),
        high=Decimal(str(payload["high"])),
        low=Decimal(str(payload["low"])),
        close=Decimal(str(payload["close"])),
        volume=int(payload.get("volume", 0)),
        bucket_start=datetime.fromisoformat(payload["bucket_start"]),
        bucket_end=datetime.fromisoformat(payload["bucket_end"]),
    )


# ---------------------------------------------------------------------------
# Order fill poller
# ---------------------------------------------------------------------------


async def _run_order_fill_poller(
    exec_engine: ExecutionEngine,
    *,
    interval_seconds: float = 10.0,
) -> None:
    """Poll every PENDING/SUBMITTED order against the broker every interval_seconds.

    Bridges the gap between order submission and fill confirmation so the
    ledger stays current during live trading — preventing wash-trade errors
    and stale risk state.
    """
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            resolved = await exec_engine.poll_pending_orders()
            if resolved:
                logger.info("order_poller.resolved", count=resolved)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("order_poller.error", error=str(exc))


# ---------------------------------------------------------------------------
# Catalyst context helper — used by signal filter
# ---------------------------------------------------------------------------


def _get_catalyst_context(symbol: str, dash_state: DashboardState) -> dict[str, Any] | None:
    """Return catalyst context dict for a symbol from the latest DashboardState report.

    Returns None if no report is available yet (filter will skip catalyst context).
    """
    report = dash_state.catalyst_reports.get(symbol.upper())
    if report is None:
        return None
    analysis = getattr(report, "analysis", None)
    if analysis is None:
        return None
    return {
        "catalyst_score": getattr(analysis, "catalyst_score", 0),
        "bias": getattr(analysis, "bias", "unknown"),
        "suggested_action": getattr(analysis, "suggested_action", "unknown"),
    }


# ---------------------------------------------------------------------------
# Catalyst research loop
# ---------------------------------------------------------------------------


async def _run_catalyst_loop(
    engine: CatalystEngine,
    symbols: list[str],
    dash_state: DashboardState,
    interval_seconds: int = 1800,
) -> None:
    """Scan FMP fundamentals + market context every 30 min and update dash state."""
    while True:
        for symbol in symbols:
            try:
                report = await engine.scan_symbol(symbol)
                dash_state.record_catalyst_report(report)
                logger.info(
                    "catalyst.report",
                    symbol=symbol,
                    score=report.analysis.catalyst_score,
                    bias=report.analysis.bias,
                    action=report.analysis.suggested_action,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("catalyst.scan_failed", symbol=symbol, error=str(exc))
        try:
            await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            raise


# ---------------------------------------------------------------------------
# TradingAgents pre-market loop
# ---------------------------------------------------------------------------


async def _run_tradingagents_loop(
    client: Any,
    symbols: list[str],
    dash_state: DashboardState,
) -> None:
    """Run multi-agent conviction analysis once per trading day (passive mode).

    Passive mode = compute + log + publish to Prometheus, but do NOT gate any
    trades. Activate as a hard filter in week 4 once 3 weeks of baseline data
    validate that conviction scores improve win rate.
    """
    from datetime import date as _date

    await asyncio.sleep(30)  # let the rest of the system warm up
    last_run_date: _date | None = None

    while True:
        today = _date.today()
        if last_run_date != today:
            logger.info("tradingagents.scan.start", date=today.isoformat(), symbols=symbols)
            for symbol in symbols:
                try:
                    result = await client.analyze(symbol, today)
                    if result is not None:
                        dash_state.record_conviction(symbol, result)
                        metrics.tradingagents_score.labels(symbol=symbol).set(result.score)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("tradingagents.scan.symbol_failed", symbol=symbol, error=str(exc))
            last_run_date = today
            logger.info("tradingagents.scan.complete", date=today.isoformat())
        try:
            await asyncio.sleep(3600)  # re-check every hour (catches post-midnight date change)
        except asyncio.CancelledError:
            raise


# ---------------------------------------------------------------------------
# Banner helper
# ---------------------------------------------------------------------------


def _banner_mode(settings: Settings, requested: str) -> str:
    if requested == "dry-run" or settings.dry_run:
        return "dry-run"
    if _connector_is_paper(settings):
        return "paper"
    return "live"


def _connector_is_paper(settings: Settings) -> bool:
    primary = settings.broker.primary.lower()
    if primary == "alpaca":
        return settings.broker.alpaca.paper
    if primary == "binance":
        return True  # only simulated environments exist
    return False


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> int:
    args = _parse_args()
    settings = get_settings(args.config)
    try:
        return asyncio.run(run(settings, args))
    except KeyboardInterrupt:
        print("[INFO] Interrupted.", flush=True)
        return 0


_ = (Order, Signal)  # keep imports stable for linters

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
