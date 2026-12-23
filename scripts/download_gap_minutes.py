"""Download the minutes around the open for the days with an opening gap.

Reads ``DAY SYMBOL,SYMBOL...`` lines and keeps, for each symbol and day, the
minutes until 10:30 and the last five of the session. That is enough to try the
gap strategy with entries an order can really get.

One file per month. A month already on disk is skipped, so running it again
after a cut goes on from there. Only prices are asked for: it never sends orders.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import os
import sys
import time
import urllib.parse
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from download_alpaca_bars import CLOSE, NEW_YORK, OPEN, PAUSE_SECONDS, _get

URL = "https://data.alpaca.markets/v2/stocks/bars"
MORNING_END = (10, 30)
LAST_MINUTES = 5

Row = tuple[str, str, float, float, float, float, int]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("--days", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not (os.environ.get("ALPACA_API_KEY") and os.environ.get("ALPACA_API_SECRET")):
        sys.exit("ERROR: faltan ALPACA_API_KEY y ALPACA_API_SECRET")
    args.out.mkdir(parents=True, exist_ok=True)

    months: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for line in args.days.read_text().splitlines():
        day, symbols = line.split()
        months[day[:7]].append((day, symbols))
    total = 0
    for month, days in months.items():
        target = args.out / f"{month}.csv.gz"
        if target.exists():
            continue
        partial = target.with_suffix(".tmp")
        count = 0
        with gzip.open(partial, "wt", newline="", encoding="utf-8") as text:
            writer = csv.writer(text)
            writer.writerow(["symbol", "time", "open", "high", "low", "close", "volume"])
            for day, symbols in days:
                rows = download(day, symbols)
                writer.writerows(rows)
                count += len(rows)
                time.sleep(PAUSE_SECONDS)
        partial.replace(target)
        total += count
        print(f"{month}: {count} velas", flush=True)
    if total == 0 and not any(args.out.glob("*.csv.gz")):
        sys.exit("ERROR: Alpaca no devolvió precios")
    return 0


def download(day: str, symbols: str) -> list[Row]:
    query = {
        # Alpaca writes share classes with a dot, Yahoo with a dash.
        "symbols": symbols.replace("-", "."),
        "timeframe": "1Min",
        "start": f"{day}T13:30:00Z",  # 9:30 in New York in summer, 8:30 in winter
        "end": f"{day}T21:00:00Z",  # 17:00 in summer, 16:00 in winter
        "limit": "10000",
        "adjustment": "raw",  # entry and exit are on the same day
        "feed": "sip",
    }
    morning: list[Row] = []
    last: dict[str, list[Row]] = defaultdict(list)
    while True:
        page = _get(URL + "?" + urllib.parse.urlencode(query))
        for symbol, bars in (page.get("bars") or {}).items():
            for bar in bars:
                local = datetime.fromisoformat(bar["t"].replace("Z", "+00:00")).astimezone(NEW_YORK)
                minute = (local.hour, local.minute)
                if not OPEN <= minute < CLOSE:
                    continue
                row = (
                    symbol,
                    f"{local:%Y-%m-%d %H:%M}",
                    *(bar[k] for k in ("o", "h", "l", "c", "v")),
                )
                if minute <= MORNING_END:
                    morning.append(row)
                else:
                    last[symbol] = [*last[symbol], row][-LAST_MINUTES:]
        token = page.get("next_page_token")
        if not token:
            return morning + [row for rows in last.values() for row in rows]
        query["page_token"] = token
        time.sleep(PAUSE_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
