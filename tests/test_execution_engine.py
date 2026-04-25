"""Execution engine — happy path, rejection path, dry-run path."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from config.settings import (
    RiskCircuitBreakerConfig,
    RiskConfig,
    RiskRules,
    VarConfig,
)
from execution import ExecutionEngine
from models import (
    AccountSnapshot,
    MarketRegime,
    Order,
    OrderStatus,
    Signal,
    SignalAction,
)
from risk.circuit_breaker import RiskCircuitBreaker, RiskTripReason
from risk.engine import RiskEngine


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


@dataclass
class StubConnector:
    equity: Decimal = Decimal("100000")
    placed: list[Order] = field(default_factory=list)
    name: str = "stub"

    async def get_equity(self) -> AccountSnapshot:
        return AccountSnapshot(
            equity=self.equity,
            cash=self.equity,
            buying_power=self.equity * 2,
            portfolio_value=Decimal("0"),
            high_water_mark=self.equity,
            as_of=datetime.now(tz=timezone.utc),
        )

    async def get_positions(self) -> list[Any]:
        return []

    async def place_order(self, order: Order) -> Order:
        self.placed.append(order)
        return order.model_copy(
            update={
                "broker_order_id": "B-" + str(uuid4())[:8],
                "status": OrderStatus.SUBMITTED,
                "submitted_at": datetime.now(tz=timezone.utc),
            }
        )


def _rules() -> RiskRules:
    return RiskRules(
        max_position_size_pct=Decimal("0.05"),
        max_total_exposure_pct=Decimal("0.70"),
        max_drawdown_pct=Decimal("0.20"),
        max_open_positions=3,
        max_consecutive_losses=4,
        cooldown_after_loss_minutes=15,
    )


def _risk_cfg() -> RiskConfig:
    return RiskConfig(
        rules=_rules(),
        circuit_breaker=RiskCircuitBreakerConfig(
            auto_reset=False, drift_alert_usd=Decimal("10.0")
        ),
        var=VarConfig(confidence_level=Decimal("0.95"), horizon_days=1),
    )


def _signal(action: SignalAction = SignalAction.ENTER_LONG) -> Signal:
    return Signal(
        strategy_id="momentum_v1",
        symbol="AAPL",
        action=action,
        confidence=0.8,
        target_price=Decimal("150.00"),
        quantity_hint=Decimal("10"),
        features={"ema_fast": 150.5, "ema_slow": 149.2},
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approved_signal_produces_submitted_order() -> None:
    connector = StubConnector()
    risk = RiskEngine(_risk_cfg(), breaker=RiskCircuitBreaker(auto_reset=False))
    engine = ExecutionEngine(
        connector=connector,
        risk_engine=risk,
        strategies=[],
    )
    result = await engine.process_signal(_signal(), reference_price=Decimal("150.00"))
    assert result.approved
    assert result.submitted
    assert result.order is not None
    assert result.order.status == OrderStatus.SUBMITTED
    assert connector.placed  # the broker saw the order


@pytest.mark.asyncio
async def test_dry_run_does_not_call_broker() -> None:
    connector = StubConnector()
    risk = RiskEngine(_risk_cfg(), breaker=RiskCircuitBreaker(auto_reset=False))
    engine = ExecutionEngine(
        connector=connector,
        risk_engine=risk,
        strategies=[],
        dry_run=True,
    )
    result = await engine.process_signal(_signal(), reference_price=Decimal("150.00"))
    assert result.approved
    assert result.submitted is False
    assert connector.placed == []
    assert result.order is not None


@pytest.mark.asyncio
async def test_tripped_breaker_rejects_signal() -> None:
    breaker = RiskCircuitBreaker(auto_reset=False)
    breaker.trip_nowait(RiskTripReason.PANIC, "unit test")
    connector = StubConnector()
    risk = RiskEngine(_risk_cfg(), breaker=breaker)
    engine = ExecutionEngine(
        connector=connector,
        risk_engine=risk,
        strategies=[],
    )
    result = await engine.process_signal(_signal(), reference_price=Decimal("150.00"))
    assert result.rejected
    assert result.order is None
    assert connector.placed == []


@pytest.mark.asyncio
async def test_idempotent_order_ids_are_unique_per_call() -> None:
    connector = StubConnector()
    risk = RiskEngine(_risk_cfg(), breaker=RiskCircuitBreaker(auto_reset=False))
    engine = ExecutionEngine(
        connector=connector,
        risk_engine=risk,
        strategies=[],
        dry_run=True,
    )
    r1 = await engine.process_signal(_signal(), reference_price=Decimal("150.00"))
    r2 = await engine.process_signal(_signal(), reference_price=Decimal("150.00"))
    assert r1.order is not None and r2.order is not None
    assert r1.order.client_order_id != r2.order.client_order_id
