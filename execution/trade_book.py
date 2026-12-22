"""Open round-trips, tracked per ``(strategy, symbol)``.

The broker nets every strategy into one position per symbol, so it can't say
who opened what. This book can: an entry fill opens a :class:`Trade`, the exit
fill of the same strategy closes it. It also keeps the stop-loss price each
entry signal asked for.

:meth:`plan` computes the outcome of a fill without changing the book, and
:meth:`commit` applies it. The engine persists in between, so a failed DB
write can be retried without counting the fill twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from models import Order, Side, Signal, SignalAction, Trade, TradeStatus

if TYPE_CHECKING:
    from collections.abc import Iterable
    from uuid import UUID

ENTRY_ACTIONS = frozenset({SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT})


@dataclass(slots=True, frozen=True)
class FillOutcome:
    """Trades touched by one fill. ``closed`` carries the realized P&L."""

    open_trade: Trade | None = None
    closed: Trade | None = None

    @property
    def trades(self) -> list[Trade]:
        return [t for t in (self.open_trade, self.closed) if t is not None]


class TradeBook:
    def __init__(self) -> None:
        self._open: dict[tuple[str, str], Trade] = {}
        self._stops: dict[UUID, Decimal] = {}  # by trade id

    def load(self, trades: Iterable[Trade]) -> None:
        self._open = {(t.strategy_id, t.symbol): t for t in trades}

    def get(self, strategy_id: str, symbol: str) -> Trade | None:
        return self._open.get((strategy_id, symbol))

    def all_open(self) -> list[Trade]:
        return list(self._open.values())

    def for_symbol(self, symbol: str) -> list[Trade]:
        return [t for t in self._open.values() if t.symbol == symbol]

    def set_stop(self, trade: Trade, stop: Decimal) -> None:
        self._stops[trade.id] = stop

    def stop_for(self, trade: Trade) -> Decimal | None:
        return self._stops.get(trade.id)

    def breached(self, symbol: str, price: Decimal) -> list[tuple[Trade, Decimal]]:
        """Open trades whose stop-loss ``price`` has reached, with that stop."""
        out: list[tuple[Trade, Decimal]] = []
        for trade in self.for_symbol(symbol):
            stop = self._stops.get(trade.id)
            if stop is None:
                continue
            if price <= stop if trade.side == Side.BUY else price >= stop:
                out.append((trade, stop))
        return out

    def net_quantity(self, symbol: str) -> Decimal:
        """Signed quantity the broker should hold given the open trades."""
        return sum(
            (
                t.entry_quantity if t.side == Side.BUY else -t.entry_quantity
                for t in self.for_symbol(symbol)
            ),
            Decimal("0"),
        )

    def plan(self, order: Order, signal: Signal) -> FillOutcome:
        """Work out what a filled ``order`` does to the book."""
        price = order.average_fill_price
        qty = order.filled_quantity
        if price is None or qty <= 0:
            return FillOutcome()
        filled_at = order.filled_at or datetime.now(tz=UTC)
        current = self.get(signal.strategy_id, signal.symbol)

        if signal.action in ENTRY_ACTIONS:
            return FillOutcome(
                open_trade=Trade(
                    id=order.id,
                    signal_id=signal.id,
                    strategy_id=signal.strategy_id,
                    symbol=signal.symbol,
                    side=order.side,
                    entry_price=price,
                    entry_quantity=qty,
                    entry_order_id=order.id,
                    entry_time=filled_at,
                    features=signal.features,
                )
            )

        if current is None:
            return FillOutcome()

        if qty >= current.entry_quantity:
            return FillOutcome(
                closed=current.close(
                    exit_price=price, exit_order_id=order.id, exit_time=filled_at
                )
            )

        # Partial exit: seal the sold part as its own trade, keep the rest open.
        part = current.model_copy(update={"id": order.id, "entry_quantity": qty})
        return FillOutcome(
            open_trade=current.model_copy(
                update={"entry_quantity": current.entry_quantity - qty}
            ),
            closed=part.close(
                exit_price=price, exit_order_id=order.id, exit_time=filled_at
            ),
        )

    def commit(self, outcome: FillOutcome) -> None:
        for trade in (outcome.closed, outcome.open_trade):
            if trade is None:
                continue
            key = (trade.strategy_id, trade.symbol)
            if trade.status == TradeStatus.OPEN:
                self._open[key] = trade
            else:
                gone = self._open.pop(key, None)
                if gone is not None and (
                    outcome.open_trade is None or outcome.open_trade.id != gone.id
                ):
                    self._stops.pop(gone.id, None)
