#!/usr/bin/env python3
"""Short the opening gaps at prices an order can get, minutes after the open.

    bash scripts/bajar_huecos_alpaca.sh        (on the server, then unpack the tar)
    python -m scripts.backtest_gap_minutes --data daily --minutes apex-huecos

The daily test sells at the same opening price that gives the signal. Here the
signal is the same, and the order goes at the first trade of a later minute. It
is closed at the first trade of the last minute.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from backtest import daily
from backtest.report import max_drawdown
from backtest.significance import gaussian_p
from scripts.backtest_daily import MORE_STOCKS, STOCKS

ENTRIES = ("09:30", "09:31", "09:35", "10:00")
COSTS = (2, 5, 10, 15)
SHARE = 0.1  # of the account in each trade
FIRST = "2016-01-04"  # Alpaca has no earlier minutes


def trades(folder: Path, minutes: pd.DataFrame, symbols: list[str], end: str) -> pd.DataFrame:
    """Result in bps, before costs, of each short for each entry time."""
    panel = daily.load_panel(folder, symbols, "2015-01-01", end)
    chosen = daily.gap(panel, short=True).intraday
    chosen[panel.days < np.datetime64(FIRST)] = 0
    bars = dict(list(minutes.groupby(["symbol", "day"])))
    found = []
    for t, n in zip(*np.nonzero(chosen), strict=True):
        day = str(panel.days[t])
        session = bars[(panel.symbols[n], day)]
        leave = session["open"].iloc[-1]
        row: dict[str, object] = {"day": day}
        for entry in ENTRIES:
            later = session[session["minute"] >= entry]
            row[entry] = -(leave / later["open"].iloc[0] - 1) * 1e4
        found.append(row)
    return pd.DataFrame(found)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path, required=True, help="daily prices")
    parser.add_argument("--minutes", type=Path, required=True, help="unpacked apex-huecos.tar")
    parser.add_argument("--end", default="2026-12-19")
    args = parser.parse_args()
    minutes = pd.concat(pd.read_csv(path) for path in sorted(args.minutes.glob("*.csv.gz")))
    minutes["day"], minutes["minute"] = minutes["time"].str[:10], minutes["time"].str[11:]
    minutes["symbol"] = minutes["symbol"].str.replace(".", "-")
    calendar = daily.load_panel(args.data, ["SPY"], FIRST, args.end).days.astype(str)

    for name, symbols in (
        ("88 empresas grandes", STOCKS),
        ("otras 244", MORE_STOCKS),
        ("las 332 juntas", STOCKS + MORE_STOCKS),
    ):
        found = trades(args.data, minutes, symbols, args.end)
        print(f"\n{name}: {len(found)} trades. Bps por trade antes de costos: ", end="")
        print(", ".join(f"{entry} {found[entry].mean():+.0f}" for entry in ENTRIES))
        for cost in COSTS:
            result = (found["09:31"] - 2 * cost) / 1e4 * SHARE
            by_day = result.groupby(found["day"]).sum().reindex(calendar, fill_value=0).to_numpy()
            sharpe = by_day.mean() / by_day.std(ddof=1) * np.sqrt(252)
            print(
                f"  9:31 con {cost} bps por lado: {by_day.mean() * 252:+.1%} por año sobre el "
                f"efectivo, Sharpe {sharpe:.2f}, caída "
                f"{max_drawdown([1.0, *np.cumprod(1 + by_day)]):.1%}, "
                f"p={gaussian_p(by_day.tolist()):.3f}"
            )


if __name__ == "__main__":
    main()
