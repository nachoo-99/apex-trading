"""Shared domain models — the vocabulary that crosses every module boundary.

Design rules
------------
* ``frozen=True``: models are immutable value objects. Mutate via
  ``model_copy(update=...)``. This keeps concurrency reasoning trivial.
* ``extra="forbid"``: unknown fields raise. Broker SDKs that add new enum
  variants surface as test failures, not silent drops.
* ``Decimal`` for anything monetary. ``float`` is a code-review blocker.
* Every ``Order`` carries a UUID ``client_order_id`` for idempotency
  (Fault-tolerance rule 3).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


class TimeInForce(StrEnum):
    DAY = "day"
    GTC = "gtc"
    IOC = "ioc"
    FOK = "fok"


class OrderStatus(StrEnum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class SignalAction(StrEnum):
    ENTER_LONG = "enter_long"
    ENTER_SHORT = "enter_short"
    EXIT_LONG = "exit_long"
    EXIT_SHORT = "exit_short"


class TradeStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class MarketRegime(StrEnum):
    TRENDING = "trending"
    RANGING = "ranging"
    VOLATILE = "volatile"
    UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


class _Domain(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        validate_assignment=True,
    )


# ---------------------------------------------------------------------------
# Signal
# ---------------------------------------------------------------------------


class Signal(_Domain):
    """Strategy-generated intention, pre-risk."""

    id: UUID = Field(default_factory=uuid4)
    strategy_id: str = Field(..., min_length=1)
    symbol: str = Field(..., min_length=1)
    action: SignalAction
    confidence: float = Field(..., ge=0.0, le=1.0)
    target_price: Decimal | None = Field(default=None, gt=0)
    stop_loss: Decimal | None = Field(default=None, gt=0)
    take_profit: Decimal | None = Field(default=None, gt=0)
    quantity_hint: Decimal | None = Field(default=None, gt=0)
    features: dict[str, float] = Field(default_factory=dict)
    regime: MarketRegime = MarketRegime.UNKNOWN
    metadata: dict[str, str] = Field(default_factory=dict)
    generated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("symbol")
    @classmethod
    def _upper_symbol(cls, v: str) -> str:
        return v.upper()


# ---------------------------------------------------------------------------
# Order
# ---------------------------------------------------------------------------


class Order(_Domain):
    """Broker-agnostic order. ``client_order_id`` enforces idempotency."""

    id: UUID = Field(default_factory=uuid4)
    client_order_id: UUID = Field(default_factory=uuid4)
    broker_order_id: str | None = None
    signal_id: UUID | None = None

    symbol: str = Field(..., min_length=1)
    side: Side
    order_type: OrderType
    quantity: Decimal = Field(..., gt=0)
    limit_price: Decimal | None = Field(default=None, gt=0)
    stop_price: Decimal | None = Field(default=None, gt=0)
    time_in_force: TimeInForce = TimeInForce.DAY

    status: OrderStatus = OrderStatus.PENDING
    filled_quantity: Decimal = Field(default=Decimal("0"), ge=0)
    average_fill_price: Decimal | None = Field(default=None, gt=0)

    submitted_at: datetime | None = None
    filled_at: datetime | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    @field_validator("symbol")
    @classmethod
    def _upper_symbol(cls, v: str) -> str:
        return v.upper()

    @model_validator(mode="after")
    def _validate_price_constraints(self) -> Order:
        if self.order_type == OrderType.LIMIT and self.limit_price is None:
            raise ValueError("LIMIT order requires limit_price")
        if self.order_type == OrderType.STOP and self.stop_price is None:
            raise ValueError("STOP order requires stop_price")
        if self.order_type == OrderType.STOP_LIMIT and (
            self.limit_price is None or self.stop_price is None
        ):
            raise ValueError("STOP_LIMIT order requires both limit_price and stop_price")
        if self.filled_quantity > self.quantity:
            raise ValueError("filled_quantity cannot exceed quantity")
        return self

    def remaining_quantity(self) -> Decimal:
        return self.quantity - self.filled_quantity

    def is_terminal(self) -> bool:
        return self.status in {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
        }


# ---------------------------------------------------------------------------
# Fill
# ---------------------------------------------------------------------------


class Fill(_Domain):
    """A single execution event. Orders can have 1+ Fills (partial fills)."""

    id: UUID = Field(default_factory=uuid4)
    order_id: UUID
    client_order_id: UUID
    broker_fill_id: str
    symbol: str
    side: Side
    quantity: Decimal = Field(..., gt=0)
    price: Decimal = Field(..., gt=0)
    commission: Decimal = Field(default=Decimal("0"), ge=0)
    filled_at: datetime = Field(default_factory=_utcnow)

    @field_validator("symbol")
    @classmethod
    def _upper_symbol(cls, v: str) -> str:
        return v.upper()

    @property
    def notional(self) -> Decimal:
        return self.quantity * self.price


# ---------------------------------------------------------------------------
# Position
# ---------------------------------------------------------------------------


class Position(_Domain):
    """Current holding for a symbol. Signed ``quantity`` (short = negative)."""

    symbol: str
    quantity: Decimal
    average_entry_price: Decimal = Field(..., gt=0)
    current_price: Decimal = Field(..., gt=0)
    unrealized_pnl: Decimal
    realized_pnl: Decimal = Decimal("0")
    opened_at: datetime

    @field_validator("symbol")
    @classmethod
    def _upper_symbol(cls, v: str) -> str:
        return v.upper()

    @property
    def market_value(self) -> Decimal:
        return self.quantity * self.current_price

    @property
    def is_long(self) -> bool:
        return self.quantity > 0

    @property
    def is_short(self) -> bool:
        return self.quantity < 0

    @property
    def is_flat(self) -> bool:
        return self.quantity == 0


# ---------------------------------------------------------------------------
# Trade
# ---------------------------------------------------------------------------


class Trade(_Domain):
    """End-to-end record of an open→close round-trip.

    A ``Trade`` is born when an entry fill lands and sealed when the exit fill
    closes the position. The learning module uses these as its labelled data
    (win/loss) joined with the features stored on the originating signal.
    """

    id: UUID = Field(default_factory=uuid4)
    signal_id: UUID | None = None
    strategy_id: str
    symbol: str
    side: Side

    entry_price: Decimal = Field(..., gt=0)
    entry_quantity: Decimal = Field(..., gt=0)
    entry_order_id: UUID
    entry_time: datetime

    exit_price: Decimal | None = Field(default=None, gt=0)
    exit_order_id: UUID | None = None
    exit_time: datetime | None = None

    realized_pnl: Decimal | None = None
    commission: Decimal = Field(default=Decimal("0"), ge=0)
    status: TradeStatus = TradeStatus.OPEN

    features: dict[str, float] = Field(default_factory=dict)

    @field_validator("symbol")
    @classmethod
    def _upper_symbol(cls, v: str) -> str:
        return v.upper()

    @model_validator(mode="after")
    def _validate_closure(self) -> Trade:
        if self.status == TradeStatus.CLOSED:
            missing = [
                f for f in ("exit_price", "exit_order_id", "exit_time", "realized_pnl")
                if getattr(self, f) is None
            ]
            if missing:
                raise ValueError(f"closed trade missing: {missing}")
        return self

    @property
    def is_win(self) -> bool | None:
        if self.realized_pnl is None:
            return None
        return self.realized_pnl > 0

    def close(
        self,
        *,
        exit_price: Decimal,
        exit_order_id: UUID,
        exit_time: datetime,
        commission: Decimal = Decimal("0"),
    ) -> Trade:
        """Return a new closed Trade with computed P&L."""
        direction = Decimal("1") if self.side == Side.BUY else Decimal("-1")
        gross_pnl = (exit_price - self.entry_price) * self.entry_quantity * direction
        realized = gross_pnl - (self.commission + commission)
        return self.model_copy(
            update={
                "exit_price": exit_price,
                "exit_order_id": exit_order_id,
                "exit_time": exit_time,
                "commission": self.commission + commission,
                "realized_pnl": realized,
                "status": TradeStatus.CLOSED,
            }
        )


# ---------------------------------------------------------------------------
# Account & market data (ancillary but referenced by risk engine)
# ---------------------------------------------------------------------------


class AccountSnapshot(_Domain):
    equity: Decimal = Field(..., gt=0)
    cash: Decimal
    buying_power: Decimal = Field(..., ge=0)
    portfolio_value: Decimal = Field(..., ge=0)
    high_water_mark: Decimal = Field(..., gt=0)
    as_of: datetime = Field(default_factory=_utcnow)

    @property
    def drawdown_pct(self) -> Decimal:
        if self.high_water_mark <= 0 or self.equity >= self.high_water_mark:
            return Decimal("0")
        return (self.high_water_mark - self.equity) / self.high_water_mark


class Quote(_Domain):
    symbol: str
    bid: Decimal = Field(..., gt=0)
    ask: Decimal = Field(..., gt=0)
    last: Decimal | None = Field(default=None, gt=0)
    timestamp: datetime = Field(default_factory=_utcnow)

    @field_validator("symbol")
    @classmethod
    def _upper_symbol(cls, v: str) -> str:
        return v.upper()

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / Decimal("2")

    @property
    def spread_bps(self) -> Decimal:
        if self.mid <= 0:
            return Decimal("0")
        return (self.ask - self.bid) / self.mid * Decimal("10000")
