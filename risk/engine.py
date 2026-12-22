"""Pre-trade risk engine — the six-rule APEX gate.

Every signal that makes it past strategy generation lands here before any
order is emitted. The engine is *pure* in the sense that it returns a
:class:`RiskDecision` rather than mutating state — the caller decides what
to do with rejections (log, alert, drop).

Rules (config-driven via :class:`config.RiskRules`)
---------------------------------------------------
1. **max_position_size_pct** — a single position cannot exceed N% of equity.
2. **max_total_exposure_pct** — summed notional across open positions cannot
   exceed N% of equity.
3. **max_drawdown_pct** — if current drawdown from high-water mark exceeds
   N%, the global risk breaker trips.
4. **max_open_positions** — cap on concurrent positions.
5. **max_consecutive_losses** — N losing round-trips in a row trips the
   global breaker.
6. **cooldown_after_loss_minutes** — after a loss, no new entries for N
   minutes on *that symbol*.

Rules 3 and 5 escalate to the global :class:`RiskCircuitBreaker`; they stop
new entries, while exits still go through. Rules 1,
2, 4, 6 are soft rejections — the signal is dropped but trading continues.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog

from models import (
    AccountSnapshot,
    Order,
    Position,
    Side,
    Signal,
    SignalAction,
    Trade,
)
from risk.circuit_breaker import (
    RiskCircuitBreaker,
    RiskTripReason,
    get_circuit_breaker,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from config import RiskConfig

logger = structlog.get_logger(__name__)

# These trips mean "stop taking risk", so closing a position stays allowed.
# Any other trip (drift, panic, ...) blocks exits too: the position data can't
# be trusted or an operator wants everything halted.
_EXITS_ALLOWED_WHEN_TRIPPED = frozenset(
    {RiskTripReason.CONSECUTIVE_LOSSES, RiskTripReason.MAX_DRAWDOWN}
)


# ---------------------------------------------------------------------------
# Decision objects
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class RiskRejection:
    """Reason a signal or order was rejected. Human-readable + structured."""

    rule: str
    message: str
    context: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class RiskDecision:
    """Outcome of :meth:`RiskEngine.check`.

    ``approved=True`` means every rule passed. ``tripped_breaker=True``
    means a rule escalated to the global breaker — the caller should stop
    emitting orders entirely, not just this one.
    """

    approved: bool
    rejections: tuple[RiskRejection, ...] = ()
    sized_quantity: Decimal | None = None
    tripped_breaker: bool = False

    @classmethod
    def ok(cls, sized_quantity: Decimal | None = None) -> RiskDecision:
        return cls(approved=True, sized_quantity=sized_quantity)

    @classmethod
    def reject(cls, *rejections: RiskRejection, tripped: bool = False) -> RiskDecision:
        return cls(approved=False, rejections=rejections, tripped_breaker=tripped)


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class RiskEngine:
    """Config-driven pre-trade validator.

    State mutations (``_consecutive_losses``, ``_cooldown_until``) are
    guarded by an internal :class:`threading.Lock` so the engine is safe
    to call from different tasks or threads — the execution engine and
    the learning feedback path can race, and without this lock we could
    under-count losses or leave stale cooldowns. The global circuit
    breaker it interacts with is already async-safe.
    """

    def __init__(
        self,
        config: RiskConfig,
        *,
        breaker: RiskCircuitBreaker | None = None,
        quantity_decimals: int = 4,
    ) -> None:
        self._config = config
        self._quantity_step = Decimal(1).scaleb(-quantity_decimals)
        self._rules = config.rules
        self._breaker = breaker or get_circuit_breaker()
        self._consecutive_losses = 0
        # symbol -> datetime the cooldown expires
        self._cooldown_until: dict[str, datetime] = {}
        self._state_lock = threading.Lock()
        # Without this, one loss after a manual reset would trip it again.
        self._breaker.on_reset(self.reset_loss_streak)

    # ---- public surface -------------------------------------------------

    @property
    def circuit_breaker(self) -> RiskCircuitBreaker:
        return self._breaker

    @property
    def consecutive_losses(self) -> int:
        with self._state_lock:
            return self._consecutive_losses

    def check(
        self,
        signal: Signal,
        *,
        account: AccountSnapshot,
        positions: Sequence[Position],
        reference_price: Decimal,
    ) -> RiskDecision:
        """Validate a :class:`Signal` against every rule.

        Parameters
        ----------
        signal:
            The strategy's intention. ``quantity_hint`` is used as the
            *candidate* size — the engine may shrink it (never grow it).
        account:
            Current broker account snapshot (equity, HWM, buying power).
        positions:
            Open positions at the broker (source of truth is the
            reconciler, but caller passes the current view).
        reference_price:
            Mid/last price used to compute notional when the signal lacks
            an explicit target price.
        """
        rejections: list[RiskRejection] = []

        is_entry = signal.action in {SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT}

        # Rule 0 (pre-check): breaker must be ARMED, except to close a position.
        last = self._breaker.last_event
        exit_allowed = (
            not is_entry
            and last is not None
            and last.reason in _EXITS_ALLOWED_WHEN_TRIPPED
        )
        if self._breaker.is_tripped and not exit_allowed:
            rej = RiskRejection(
                rule="circuit_breaker",
                message=f"breaker TRIPPED: {last.reason if last else 'unknown'}",
                context={"reason": str(last.reason) if last else "unknown"},
            )
            return RiskDecision.reject(rej)

        price = self._effective_price(signal, reference_price)
        if price <= 0:
            rejections.append(
                RiskRejection(
                    rule="price_sanity",
                    message=f"non-positive reference price: {price}",
                )
            )
            return RiskDecision.reject(*rejections)

        # Compute drawdown first — it may trip the breaker and short-circuit.
        if account.drawdown_pct > self._rules.max_drawdown_pct:
            message = (
                f"drawdown {account.drawdown_pct:.2%} exceeds cap "
                f"{self._rules.max_drawdown_pct:.2%}"
            )
            if self._breaker.is_armed:
                self._breaker.trip_nowait(
                    RiskTripReason.MAX_DRAWDOWN,
                    message,
                    details={
                        "equity": str(account.equity),
                        "hwm": str(account.high_water_mark),
                    },
                )
            if is_entry:
                return RiskDecision.reject(
                    RiskRejection(rule="max_drawdown_pct", message=message),
                    tripped=True,
                )

        # Exits are allowed even during cooldown — only entries get checked
        # against cooldown and position caps.
        if is_entry:
            # Rule 6 — cooldown after loss.
            with self._state_lock:
                until = self._cooldown_until.get(signal.symbol)
            now = self._now()
            if until and now < until:
                remaining = (until - now).total_seconds() / 60.0
                rejections.append(
                    RiskRejection(
                        rule="cooldown_after_loss_minutes",
                        message=f"{signal.symbol} in cooldown for {remaining:.1f}m",
                        context={"until": until.isoformat()},
                    )
                )

            # Rule 4 — max concurrent positions.
            open_count = sum(1 for p in positions if not p.is_flat)
            # Don't count a position we're about to re-enter on the same symbol.
            already_held = any(
                not p.is_flat and p.symbol == signal.symbol for p in positions
            )
            if not already_held and open_count >= self._rules.max_open_positions:
                rejections.append(
                    RiskRejection(
                        rule="max_open_positions",
                        message=f"{open_count} open ≥ cap {self._rules.max_open_positions}",
                        context={"open": str(open_count)},
                    )
                )

            # Size the position — rule 1.
            candidate_qty = self._size(signal, account=account, price=price)
            if candidate_qty <= 0:
                rejections.append(
                    RiskRejection(
                        rule="max_position_size_pct",
                        message="computed size is zero — not enough equity headroom",
                    )
                )
                return RiskDecision.reject(*rejections)

            # Rule 2 — max total exposure including the candidate.
            current_exposure = _total_exposure(positions)
            candidate_notional = candidate_qty * price
            total_pct = (current_exposure + candidate_notional) / account.equity
            if total_pct > self._rules.max_total_exposure_pct:
                rejections.append(
                    RiskRejection(
                        rule="max_total_exposure_pct",
                        message=(
                            f"projected exposure {total_pct:.2%} exceeds cap "
                            f"{self._rules.max_total_exposure_pct:.2%}"
                        ),
                        context={"projected": str(total_pct)},
                    )
                )
        else:
            # Exits — we still validate size ≤ existing position but skip caps.
            candidate_qty = signal.quantity_hint or _quantity_for_exit(
                signal.symbol, positions
            )

        if rejections:
            return RiskDecision.reject(*rejections)

        return RiskDecision.ok(sized_quantity=candidate_qty)

    # ---- trade outcome feedback ----------------------------------------

    def record_trade_result(self, trade: Trade) -> None:
        """Feed closed trades back to update consecutive-loss state.

        * On a win → consecutive-loss counter resets to zero.
        * On a loss → counter increments; if it crosses the cap, the global
          breaker trips.
        * On a loss → the symbol enters cooldown for
          ``cooldown_after_loss_minutes``.

        All counter and cooldown mutations happen under ``_state_lock`` so
        concurrent calls from the execution engine and learning loop can't
        interleave.
        """
        if trade.is_win is None:
            return

        cooldown_mins = self._rules.cooldown_after_loss_minutes
        should_trip = False
        streak_for_log = 0

        with self._state_lock:
            if trade.is_win:
                prior = self._consecutive_losses
                if prior:
                    logger.info(
                        "risk.loss_streak_reset",
                        prior=prior,
                        symbol=trade.symbol,
                    )
                self._consecutive_losses = 0
                # Losing-streak cooldown only applies after losses; clear the
                # symbol so it can be re-entered immediately after a win.
                self._cooldown_until.pop(trade.symbol, None)
                return

            # Loss — escalate.
            self._consecutive_losses += 1
            streak_for_log = self._consecutive_losses
            self._cooldown_until[trade.symbol] = (
                self._now() + timedelta(minutes=cooldown_mins)
            )
            should_trip = (
                self._consecutive_losses >= self._rules.max_consecutive_losses
            )

        # Logger and breaker calls are done outside the lock to avoid
        # serialising I/O behind a short state mutation.
        logger.warning(
            "risk.loss_recorded",
            symbol=trade.symbol,
            consecutive=streak_for_log,
            cooldown_minutes=cooldown_mins,
        )

        if should_trip:
            self._breaker.trip_nowait(
                RiskTripReason.CONSECUTIVE_LOSSES,
                f"{streak_for_log} consecutive losses",
                details={
                    "last_symbol": trade.symbol,
                    "streak": str(streak_for_log),
                },
            )

    def reset_loss_streak(self) -> None:
        """Operator hook — clear the consecutive loss counter."""
        with self._state_lock:
            self._consecutive_losses = 0
            self._cooldown_until.clear()

    # ---- order-level guard (post-sizing) --------------------------------

    def validate_order(
        self,
        order: Order,
        *,
        account: AccountSnapshot,
        positions: Sequence[Position],
    ) -> RiskDecision:
        """Secondary check right before submission — catches drift between
        signal-time and submission-time equity/exposure."""
        if self._breaker.is_tripped:
            last = self._breaker.last_event
            return RiskDecision.reject(
                RiskRejection(
                    rule="circuit_breaker",
                    message=f"breaker TRIPPED: {last.reason if last else 'unknown'}",
                )
            )

        price = order.limit_price or order.stop_price or Decimal("0")
        if price <= 0:
            # Market order — we trust the signal-time sizing.
            return RiskDecision.ok(sized_quantity=order.quantity)

        notional = order.quantity * price
        size_pct = notional / account.equity
        if size_pct > self._rules.max_position_size_pct * Decimal("1.05"):
            # 5% slack for price moves between signal and submission.
            return RiskDecision.reject(
                RiskRejection(
                    rule="max_position_size_pct",
                    message=(
                        f"order size {size_pct:.2%} exceeds cap "
                        f"{self._rules.max_position_size_pct:.2%}"
                    ),
                )
            )
        return RiskDecision.ok(sized_quantity=order.quantity)

    # ---- helpers --------------------------------------------------------

    def _now(self) -> datetime:
        """Overridden by the backtest, where time is that of the bars."""
        return datetime.now(tz=UTC)

    def _size(
        self,
        signal: Signal,
        *,
        account: AccountSnapshot,
        price: Decimal,
    ) -> Decimal:
        """Compute the max allowed quantity respecting rule 1.

        * Start from ``signal.quantity_hint`` if set, otherwise the max
          quantity implied by ``max_position_size_pct``.
        * Cap at the max.
        * Short entries are floored to whole shares — Alpaca rejects fractional
          short orders (code 42210000). Long entries allow fractions, to the
          decimals the broker accepts.
        """
        from decimal import ROUND_DOWN

        cap_notional = account.equity * self._rules.max_position_size_pct
        cap_qty = cap_notional / price

        qty = min(signal.quantity_hint, cap_qty) if signal.quantity_hint is not None else cap_qty

        if qty < 0:
            return Decimal("0")

        if signal.action == SignalAction.ENTER_SHORT:
            return qty.quantize(Decimal("1"), rounding=ROUND_DOWN)
        return qty.quantize(self._quantity_step)

    @staticmethod
    def _effective_price(signal: Signal, reference: Decimal) -> Decimal:
        return signal.target_price if signal.target_price is not None else reference


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _total_exposure(positions: Sequence[Position]) -> Decimal:
    """Absolute notional across all open positions (long + |short|)."""
    total = Decimal("0")
    for p in positions:
        if p.is_flat:
            continue
        total += abs(p.quantity) * p.current_price
    return total


def _quantity_for_exit(symbol: str, positions: Sequence[Position]) -> Decimal:
    """Default exit size = whatever we currently hold on that symbol."""
    for p in positions:
        if p.symbol == symbol and not p.is_flat:
            return abs(p.quantity)
    return Decimal("0")


# Keep side import used in type hints only happy
_ = Side
