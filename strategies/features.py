"""Feature calculators — no numpy dependency for phase 2 bootstrap.

We implement the small set of indicators the two bundled strategies need:
EMA, RSI, ATR, Bollinger bands, and ADX. They're done with pure
:class:`decimal.Decimal` + :class:`collections.deque` so they're exact and
allocator-friendly at 1-bar-per-symbol-per-minute rates.

A :class:`FeatureWindow` owns one rolling buffer per symbol. Strategies
call :meth:`update(bar)` and read :attr:`values` — a read-only snapshot.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from feeds.aggregator import Bar

_ZERO = Decimal("0")


# ---------------------------------------------------------------------------
# Snapshot type
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class FeatureValues:
    close: Decimal
    ema_fast: Decimal | None
    ema_slow: Decimal | None
    rsi: Decimal | None
    atr: Decimal | None
    bollinger_upper: Decimal | None
    bollinger_middle: Decimal | None
    bollinger_lower: Decimal | None
    adx: Decimal | None
    volatility: Decimal | None

    def as_dict(self) -> dict[str, float]:
        """Float representation for learning module / JSON payloads."""
        out: dict[str, float] = {"close": float(self.close)}
        for name in (
            "ema_fast", "ema_slow", "rsi", "atr",
            "bollinger_upper", "bollinger_middle", "bollinger_lower",
            "adx", "volatility",
        ):
            val = getattr(self, name)
            if val is not None:
                out[name] = float(val)
        return out


# ---------------------------------------------------------------------------
# Rolling state per symbol
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _SymbolState:
    closes: deque[Decimal] = field(default_factory=lambda: deque(maxlen=200))
    highs: deque[Decimal] = field(default_factory=lambda: deque(maxlen=200))
    lows: deque[Decimal] = field(default_factory=lambda: deque(maxlen=200))
    ema_fast: Decimal | None = None
    ema_slow: Decimal | None = None
    # Sized by the window: the averages run over the whole buffer.
    gains: deque[Decimal] = field(default_factory=lambda: deque(maxlen=14))
    losses: deque[Decimal] = field(default_factory=lambda: deque(maxlen=14))
    trs: deque[Decimal] = field(default_factory=lambda: deque(maxlen=14))
    prev_close: Decimal | None = None
    plus_dm: deque[Decimal] = field(default_factory=lambda: deque(maxlen=14))
    minus_dm: deque[Decimal] = field(default_factory=lambda: deque(maxlen=14))


# ---------------------------------------------------------------------------
# Feature window
# ---------------------------------------------------------------------------


class FeatureWindow:
    """Per-symbol indicator calculator."""

    def __init__(
        self,
        *,
        ema_fast_period: int = 12,
        ema_slow_period: int = 26,
        rsi_period: int = 14,
        atr_period: int = 14,
        bollinger_period: int = 20,
        bollinger_k: Decimal = Decimal("2"),
        adx_period: int = 14,
    ) -> None:
        self._ema_fast_period = ema_fast_period
        self._ema_slow_period = ema_slow_period
        self._rsi_period = rsi_period
        self._atr_period = atr_period
        self._bb_period = bollinger_period
        self._bb_k = bollinger_k
        self._adx_period = adx_period
        self._state: dict[str, _SymbolState] = {}
        self._latest: dict[str, FeatureValues] = {}

    # ------------------------------------------------------------------

    def update(self, bar: Bar) -> FeatureValues:
        st = self._state.get(bar.symbol)
        if st is None:
            st = self._state[bar.symbol] = _SymbolState(
                gains=deque(maxlen=self._rsi_period),
                losses=deque(maxlen=self._rsi_period),
            )
        close = bar.close
        high = bar.high
        low = bar.low

        # Close history.
        st.closes.append(close)
        st.highs.append(high)
        st.lows.append(low)

        # True range + +DM/-DM (need previous high/low too — rough but ok).
        if st.prev_close is not None:
            tr = max(
                high - low,
                abs(high - st.prev_close),
                abs(low - st.prev_close),
            )
            st.trs.append(tr)
            up_move = high - (st.highs[-2] if len(st.highs) >= 2 else high)
            down_move = (st.lows[-2] if len(st.lows) >= 2 else low) - low
            plus = up_move if (up_move > down_move and up_move > 0) else _ZERO
            minus = down_move if (down_move > up_move and down_move > 0) else _ZERO
            st.plus_dm.append(plus)
            st.minus_dm.append(minus)

        # RSI gains/losses.
        if st.prev_close is not None:
            delta = close - st.prev_close
            if delta > 0:
                st.gains.append(delta)
                st.losses.append(_ZERO)
            else:
                st.gains.append(_ZERO)
                st.losses.append(-delta)

        st.prev_close = close

        # EMAs (Wilder smoothing).
        st.ema_fast = _ema_step(close, st.ema_fast, self._ema_fast_period)
        st.ema_slow = _ema_step(close, st.ema_slow, self._ema_slow_period)

        values = FeatureValues(
            close=close,
            ema_fast=st.ema_fast if len(st.closes) >= self._ema_fast_period else None,
            ema_slow=st.ema_slow if len(st.closes) >= self._ema_slow_period else None,
            rsi=_rsi(st.gains, st.losses, self._rsi_period),
            atr=_mean(st.trs) if len(st.trs) >= self._atr_period else None,
            bollinger_upper=None,
            bollinger_middle=None,
            bollinger_lower=None,
            adx=_adx(st, self._adx_period),
            volatility=_stdev(st.closes, self._bb_period),
        )

        upper, middle, lower = _bollinger(st.closes, self._bb_period, self._bb_k)
        values = FeatureValues(
            close=values.close,
            ema_fast=values.ema_fast,
            ema_slow=values.ema_slow,
            rsi=values.rsi,
            atr=values.atr,
            bollinger_upper=upper,
            bollinger_middle=middle,
            bollinger_lower=lower,
            adx=values.adx,
            volatility=values.volatility,
        )
        self._latest[bar.symbol] = values
        return values

    def latest(self, symbol: str) -> FeatureValues | None:
        return self._latest.get(symbol)

    def seed(self, symbol: str, bars: Iterable[Bar]) -> None:
        """Backfill state — used at startup from DB history."""
        for bar in bars:
            self.update(bar)


# ---------------------------------------------------------------------------
# Indicator primitives
# ---------------------------------------------------------------------------


def _ema_step(
    value: Decimal, previous: Decimal | None, period: int
) -> Decimal:
    alpha = Decimal("2") / Decimal(period + 1)
    if previous is None:
        return value
    return (value * alpha) + (previous * (Decimal("1") - alpha))


def _rsi(
    gains: deque[Decimal], losses: deque[Decimal], period: int
) -> Decimal | None:
    if len(gains) < period or len(losses) < period:
        return None
    avg_gain = _mean(gains) or _ZERO
    avg_loss = _mean(losses) or _ZERO
    if avg_loss == 0:
        return Decimal("100")
    rs = avg_gain / avg_loss
    return Decimal("100") - (Decimal("100") / (Decimal("1") + rs))


def _adx(state: _SymbolState, period: int) -> Decimal | None:
    if (
        len(state.trs) < period
        or len(state.plus_dm) < period
        or len(state.minus_dm) < period
    ):
        return None
    atr = _mean(state.trs) or _ZERO
    if atr == 0:
        return _ZERO
    plus_di = (_mean(state.plus_dm) or _ZERO) / atr * Decimal("100")
    minus_di = (_mean(state.minus_dm) or _ZERO) / atr * Decimal("100")
    denom = plus_di + minus_di
    if denom == 0:
        return _ZERO
    return abs(plus_di - minus_di) / denom * Decimal("100")


def _bollinger(
    closes: deque[Decimal], period: int, k: Decimal
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    if len(closes) < period:
        return None, None, None
    window = list(closes)[-period:]
    mean = sum(window, _ZERO) / Decimal(period)
    var = sum(((c - mean) ** 2 for c in window), _ZERO) / Decimal(period)
    std = var.sqrt() if hasattr(var, "sqrt") else Decimal(str(float(var) ** 0.5))
    return mean + k * std, mean, mean - k * std


def _mean(buf: deque[Decimal]) -> Decimal | None:
    if not buf:
        return None
    return sum(buf, _ZERO) / Decimal(len(buf))


def _stdev(buf: deque[Decimal], period: int) -> Decimal | None:
    if len(buf) < period:
        return None
    window = list(buf)[-period:]
    mean = sum(window, _ZERO) / Decimal(period)
    var = sum(((c - mean) ** 2 for c in window), _ZERO) / Decimal(period)
    return Decimal(str(float(var) ** 0.5))
