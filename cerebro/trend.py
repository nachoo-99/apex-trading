"""Trend following: Chan's Example 6.1, with the drawdown insurance of his chapter 8.

* Daily, each part on its own: a signal to buy if it closed above its close of
  250 sessions ago. The share held is the average of the last 25 signals, so it
  enters and leaves in steps.
* Everything shrinks as the account nears a 30% fall from its peak, and at 30%
  it stays in cash until a person re-arms it.

Same parts, limits, costs and timing as ``engine``: it decides with the previous
day's close and trades at the current one. It never borrows or sells short.
"""

from __future__ import annotations

from datetime import date

from cerebro.engine import (
    CASH,
    COST,
    STOCKS,
    WEIGHTS,
    Closes,
    PriceError,
    State,
    close_day,
    daily_growth,
    describe,
)

NAME = "Tendencia"
LOOKBACK = 250
STEPS = 25
BRAKE_DRAWDOWN = 0.30
# Half of the Kelly leverage of these rules, measured only with 2002-2012.
HALF_KELLY = 4.92
# Smaller differences, as a share of the account, aren't worth a trade.
MIN_CHANGE = 0.02


def target_weights(closes: Closes, day: date) -> dict[str, float]:
    """Weight of each part before the insurance, looking only at closes up to ``day``."""
    needed = LOOKBACK + STEPS
    window = [d for d in sorted(closes) if d <= day][-needed:]
    if len(window) < needed:
        raise PriceError(f"hacen falta {needed} cierres hasta {day} y hay {len(window)}")
    pairs = list(zip(window[:STEPS], window[LOOKBACK:], strict=True))
    targets = {}
    for symbol, weight in WEIGHTS.items():
        signals = sum(closes[now][symbol] > closes[then][symbol] for then, now in pairs)
        targets[symbol] = weight * signals / STEPS
    return targets


def insurance(drawdown: float) -> float:
    """Share of the targets to hold: 1 until a fall of about 12%, 0 at the limit."""
    cushion = max(0.0, BRAKE_DRAWDOWN - drawdown) / (1 - drawdown)
    return min(1.0, HALF_KELLY * cushion)


def advance(state: State, closes: Closes) -> list[str]:
    """Process every day after ``state.last_day``. Returns what a person should know."""
    days = sorted(closes)
    previous = date.fromisoformat(state.last_day)
    if previous not in closes:
        raise PriceError(f"faltan los precios del {previous}, el último día procesado")
    events: list[str] = []
    for day in days[days.index(previous) + 1 :]:
        growth = daily_growth(closes, previous, day, state)
        share = 0.0 if state.braked else insurance(state.drawdown)
        targets = {s: w * share for s, w in target_weights(closes, previous).items()}

        for symbol, change in growth.items():
            state.values[symbol] *= change
        state.benchmark *= growth[STOCKS]
        state.peak = max(state.peak, state.equity)
        if _trade(state, targets, day):
            held = {s: state.values[s] / state.equity for s in WEIGHTS}
            events.append(f"{day}: {describe(held)}")
        state.rebalance_next = False
        if not state.braked and state.drawdown >= BRAKE_DRAWDOWN:
            state.braked = True
            events.append(
                f"{day}: LÍMITE. La cuenta cayó {state.drawdown:.1%} desde su máximo. "
                "Al próximo cierre vende lo que quede y no compra hasta que la rearmes."
            )
        close_day(state, day)
        previous = day
    return events


def _trade(state: State, targets: dict[str, float], day: date) -> bool:
    equity = state.equity
    changes = {}
    for symbol, weight in targets.items():
        change = equity * weight - state.values[symbol]
        closing = weight == 0 and state.values[symbol] > 0
        if closing or abs(change) > MIN_CHANGE * equity or (state.rebalance_next and change):
            changes[symbol] = change
    # Sell first. Parts left alone can have grown past their weight, so what is
    # wanted may cost more than the cash there is: then buy less of everything.
    for symbol, change in changes.items():
        if change < 0:
            state.values[symbol] += change
            state.values[CASH] -= change * (1 - COST[symbol])
    bill = sum(c * (1 + COST[s]) for s, c in changes.items() if c > 0)
    fits = min(1.0, state.values[CASH] / bill) if bill else 1.0
    for symbol in [s for s, c in changes.items() if c > 0]:
        changes[symbol] *= fits
        state.values[symbol] += changes[symbol]
        state.values[CASH] -= changes[symbol] * (1 + COST[symbol])
    state.values[CASH] = max(0.0, state.values[CASH])  # rounding
    done = [(s, round(c, 2)) for s, c in changes.items() if abs(c) >= 0.01]
    state.trades += [{"day": day.isoformat(), "symbol": s, "amount": c} for s, c in done]
    return bool(done)
