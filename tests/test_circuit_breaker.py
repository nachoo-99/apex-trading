"""Global risk circuit breaker behavioural tests."""

from __future__ import annotations

import asyncio

import pytest

from risk.circuit_breaker import (
    RiskCircuitBreaker,
    RiskCircuitBreakerError,
    RiskCircuitState,
    RiskTripReason,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Initial state
# ---------------------------------------------------------------------------


def test_starts_armed() -> None:
    b = RiskCircuitBreaker()
    assert b.is_armed
    assert not b.is_tripped
    assert b.state == RiskCircuitState.ARMED
    assert b.last_event is None


# ---------------------------------------------------------------------------
# Tripping
# ---------------------------------------------------------------------------


def test_trip_nowait_sets_state_and_event() -> None:
    b = RiskCircuitBreaker()
    event = b.trip_nowait(RiskTripReason.MAX_DRAWDOWN, "dd exceeded")
    assert b.is_tripped
    assert event.reason == RiskTripReason.MAX_DRAWDOWN
    assert b.last_event is event


def test_async_trip_records_event() -> None:
    b = RiskCircuitBreaker()
    event = _run(b.trip(RiskTripReason.CONSECUTIVE_LOSSES, "4 in a row"))
    assert b.is_tripped
    assert event.reason == RiskTripReason.CONSECUTIVE_LOSSES


def test_ensure_armed_raises_when_tripped() -> None:
    b = RiskCircuitBreaker()
    b.trip_nowait(RiskTripReason.PANIC, "boom")
    with pytest.raises(RiskCircuitBreakerError) as ei:
        b.ensure_armed()
    assert ei.value.reason == RiskTripReason.PANIC


def test_ensure_armed_noop_when_armed() -> None:
    RiskCircuitBreaker().ensure_armed()  # should not raise


# ---------------------------------------------------------------------------
# Manual reset
# ---------------------------------------------------------------------------


def test_reset_requires_operator() -> None:
    b = RiskCircuitBreaker()
    b.trip_nowait(RiskTripReason.PANIC, "boom")
    with pytest.raises(ValueError):
        _run(b.reset(operator=""))


def test_reset_rearms() -> None:
    b = RiskCircuitBreaker()
    b.trip_nowait(RiskTripReason.PANIC, "boom")
    _run(b.reset(operator="human-1"))
    assert b.is_armed


def test_reset_is_idempotent_when_armed() -> None:
    b = RiskCircuitBreaker()
    _run(b.reset(operator="human-1"))
    assert b.is_armed


# ---------------------------------------------------------------------------
# Listeners
# ---------------------------------------------------------------------------


def test_trip_fires_listeners() -> None:
    b = RiskCircuitBreaker()
    calls = []
    b.on_trip(lambda event: calls.append(event))

    b.trip_nowait(RiskTripReason.PANIC, "hi")
    assert len(calls) == 1
    assert calls[0].reason == RiskTripReason.PANIC


def test_listener_error_does_not_break_trip() -> None:
    b = RiskCircuitBreaker()

    def bad(_):  # type: ignore[no-untyped-def]
        raise RuntimeError("listener exploded")

    b.on_trip(bad)
    # Should not raise — the trip itself must succeed even if a listener fails.
    b.trip_nowait(RiskTripReason.PANIC, "hi")
    assert b.is_tripped


# ---------------------------------------------------------------------------
# Latching
# ---------------------------------------------------------------------------


def test_second_trip_updates_event_but_stays_tripped() -> None:
    b = RiskCircuitBreaker()
    b.trip_nowait(RiskTripReason.PANIC, "first")
    b.trip_nowait(RiskTripReason.CONSECUTIVE_LOSSES, "second")
    assert b.is_tripped
    assert b.last_event.reason == RiskTripReason.CONSECUTIVE_LOSSES
    assert b.last_event.message == "second"
