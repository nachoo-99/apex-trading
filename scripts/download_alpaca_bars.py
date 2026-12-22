"""Download past one-minute stock prices from Alpaca for the backtest.

Reads ALPACA_API_KEY and ALPACA_API_SECRET from the environment and writes one
``SYMBOL-1m.csv.gz`` per symbol. It only asks for prices: it never sends orders.
Rows are written as they arrive, so memory use stays flat. Only the standard
library is used.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

URL = "https://data.alpaca.markets/v2/stocks/{symbol}/bars"
NEW_YORK = ZoneInfo("America/New_York")
OPEN, CLOSE = (9, 30), (16, 0)
PAUSE_SECONDS = 0.5  # the running bot uses the same keys and the same quota
ATTEMPTS = 6


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--start", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="YYYY-MM-DD, not included")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not (os.environ.get("ALPACA_API_KEY") and os.environ.get("ALPACA_API_SECRET")):
        sys.exit("ERROR: faltan ALPACA_API_KEY y ALPACA_API_SECRET")
    args.out.mkdir(parents=True, exist_ok=True)
    for symbol in args.symbols:
        rows = download(symbol, args.start, args.end, args.out)
        print(f"{symbol}: {rows} velas", flush=True)
        if rows == 0:
            sys.exit(f"ERROR: Alpaca no devolvió precios de {symbol}")
    return 0


def download(symbol: str, start: str, end: str, out: Path) -> int:
    """Write the regular-session bars of ``symbol``. Returns how many."""
    query = {
        "timeframe": "1Min",
        "start": start,
        "end": end,
        "limit": "10000",
        "adjustment": "all",  # splits and dividends, or ex-dates would look like losses
        "feed": "sip",  # every US exchange; free when older than 15 minutes
    }
    target = out / f"{symbol}-1m.csv.gz"
    partial = target.with_suffix(".tmp")
    count = 0
    with gzip.open(partial, "wt", newline="", encoding="utf-8") as text:
        writer = csv.writer(text)
        writer.writerow(["time", "open", "high", "low", "close", "volume"])
        while True:
            page = _get(URL.format(symbol=symbol) + "?" + urllib.parse.urlencode(query))
            for bar in page.get("bars") or []:
                opened = datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))
                local = opened.astimezone(NEW_YORK)
                if OPEN <= (local.hour, local.minute) < CLOSE:
                    writer.writerow(
                        [int(opened.timestamp()), *(bar[k] for k in ("o", "h", "l", "c", "v"))]
                    )
                    count += 1
            token = page.get("next_page_token")
            if not token:
                break
            query["page_token"] = token
            time.sleep(PAUSE_SECONDS)
    partial.replace(target)
    return count


def _get(url: str) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={
            "APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
            "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"],
        },
    )
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return dict(json.load(response))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                detail = exc.read().decode(errors="replace")[:300]
                sys.exit(f"ERROR: Alpaca respondió {exc.code}: {detail}")
        except OSError:
            pass  # timeouts and dropped connections
        time.sleep(2**attempt)
    sys.exit("ERROR: Alpaca no responde. Probá de nuevo en unos minutos.")


if __name__ == "__main__":
    sys.exit(main())
