#!/usr/bin/env python3
"""Replay the rules of ``cerebro/`` on many years of prices, with the code that runs daily.

    python3 scripts/download_daily_bars.py --out daily SPY IEF GLD BTC-USD ^IRX
    python -m scripts.backtest_cerebro --data daily [--start 2006-01-01] [--cost 3]

Before Bitcoin has prices it is held at a fixed one, so its 10% stays in cash.
"""

from __future__ import annotations

import argparse
import csv
import math
import statistics
from datetime import date
from pathlib import Path

from cerebro import engine

FILES = {"SPY": "SPY", "IEF": "IEF", "GLD": "GLD", engine.CRYPTO: "BTC-USD"}


def read(folder: Path, name: str) -> dict[date, float]:
    with (folder / f"{name}.csv").open(newline="") as file:
        return {date.fromisoformat(r["day"]): float(r["close"]) for r in csv.DictReader(file)}


def load(folder: Path) -> engine.Closes:
    """Days that every fund has. Cash grows at the rate of the 13-week Treasury bill."""
    prices = {symbol: read(folder, name) for symbol, name in FILES.items()}
    rates = read(folder, "^IRX")
    first_bitcoin = min(prices[engine.CRYPTO])
    days = sorted(set.intersection(*(set(prices[s]) for s in FILES if s != engine.CRYPTO)))
    closes: engine.Closes = {}
    bill, rate, coin = 100.0, 0.0, prices[engine.CRYPTO][first_bitcoin]
    for i, day in enumerate(days):
        if i:
            bill *= 1 + rate * (day - days[i - 1]).days / 365
        rate = rates.get(day, rate * 100) / 100
        coin = prices[engine.CRYPTO].get(day, coin)
        closes[day] = {s: prices[s][day] for s in FILES if s != engine.CRYPTO}
        closes[day] |= {engine.CRYPTO: coin, engine.CASH: bill}
    return closes


def measure(equity: list[float], cash: list[float], years: float) -> str:
    excess = [b / a - d / c for a, b, c, d in zip(equity, equity[1:], cash, cash[1:], strict=False)]
    peak, fall = 0.0, 0.0
    for value in equity:
        peak = max(peak, value)
        fall = max(fall, 1 - value / peak)
    yearly = (equity[-1] / equity[0]) ** (1 / years) - 1
    sharpe = statistics.fmean(excess) / statistics.stdev(excess) * math.sqrt(252)
    return f"{yearly:7.1%} por año   caída {fall:6.1%}   Sharpe {sharpe:5.2f}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2015, 11, 1))
    parser.add_argument("--cost", type=float, default=1, help="multiplica los costos")
    parser.add_argument("--years", action="store_true", help="ganancia de cada año")
    args = parser.parse_args()

    closes = load(args.data)
    for symbol in engine.COST:
        engine.COST[symbol] *= args.cost
    first = min(d for d in closes if d >= args.start)
    days = [d for d in sorted(closes) if d >= first]
    years = (days[-1] - days[0]).days / 365.25
    cash = [closes[d][engine.CASH] for d in days]
    print(f"{days[0]} a {days[-1]}, costos x{args.cost:g}")
    stocks = [closes[d][engine.STOCKS] for d in days]
    print(f"{'Bolsa':<10} {measure(stocks, cash, years)}")
    alone = {name: {name: 1.0} for name in engine.RULES}
    for label, shares in {"Cuenta": engine.SHARES, **alone}.items():
        state = engine.new_state(first, 10_000)
        engine.SHARES = shares
        engine.advance(state, closes)
        equity = [state.initial, *(d["equity"] for d in state.days)]
        note = "   terminó frenada" if state.braked else ""
        result = measure(equity, cash, years)
        print(f"{label:<10} {result}   {len(state.trades)} órdenes{note}")
        if args.years:
            last = {d["day"][:4]: d["equity"] for d in state.days}
            ends = [state.initial, *last.values()]
            gains = zip(last, ends, ends[1:], strict=False)
            print("   " + "  ".join(f"{y} {b / a - 1:+.1%}" for y, a, b in gains))


if __name__ == "__main__":
    main()
