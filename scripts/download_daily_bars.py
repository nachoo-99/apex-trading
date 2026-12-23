#!/usr/bin/env python3
"""Download daily bars, adjusted for splits and dividends, from Yahoo Finance.

    python3 scripts/download_daily_bars.py --out daily SPY TLT BTC-USD ^IRX

Writes one SYMBOL.csv per symbol. No key is needed. Two limits matter for a
backtest: companies that were delisted are missing, and the open is the
consolidated one, which an order at the open doesn't always get.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}?period1=0&period2={}&interval=1d"
_TRIES = 4


def fetch(symbol: str) -> dict:
    url = _URL.format(urllib.parse.quote(symbol), int(time.time()))
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(1, _TRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)["chart"]["result"][0]
        except urllib.error.HTTPError as error:
            if error.code == 404 or attempt == _TRIES:
                raise
        except OSError:
            if attempt == _TRIES:
                raise
        time.sleep(2 * attempt)
    raise AssertionError


def rows(chart: dict) -> list[tuple[str, float, float, float, float]]:
    """(day, open, high, low, close), all scaled by the adjustment of the close."""
    quote = chart["indicators"]["quote"][0]
    adjusted = chart["indicators"]["adjclose"][0]["adjclose"]
    offset = chart["meta"]["gmtoffset"]
    found = {}
    for moment, *prices, final in zip(
        chart["timestamp"], *(quote[k] for k in ("open", "high", "low", "close")), adjusted,
        strict=True,
    ):  # fmt: skip
        if None in prices or final is None or min(prices) <= 0:
            continue
        day = datetime.fromtimestamp(moment + offset, UTC).date().isoformat()
        found[day] = (day, *(price * final / prices[-1] for price in prices))
    return list(found.values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("symbols", nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    def save(symbol: str) -> str:
        try:
            chart = fetch(symbol)
            bars = rows(chart)
        except (OSError, KeyError, TypeError) as error:
            return f"{symbol}: no data ({error})"
        with (args.out / f"{symbol}.csv").open("w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(("day", "open", "high", "low", "close"))
            writer.writerows((day, *(f"{p:.8g}" for p in prices)) for day, *prices in bars)
        # The name matters: a delisted company's ticker can belong to another one now.
        name = chart["meta"].get("longName", "?")
        return f"{symbol}: {len(bars)} days from {bars[0][0]} to {bars[-1][0]}, {name}"

    with ThreadPoolExecutor(4) as pool:
        for line in pool.map(save, args.symbols):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
