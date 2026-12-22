"""Daily closes from Alpaca, adjusted for splits and dividends. It never sends orders."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from cerebro.engine import CASH, WEIGHTS, Closes, PriceError

if TYPE_CHECKING:
    from collections.abc import Callable

URL = "https://data.alpaca.markets/v2/stocks/bars"
NEW_YORK = ZoneInfo("America/New_York")
CLOSED_BY = (16, 30)  # a day's bar is still changing before this
HISTORY = timedelta(days=400)  # enough for 200 closes
MAX_AGE = timedelta(days=5)  # longer than any holiday weekend
ATTEMPTS = 5


def daily_closes(
    since: date | None, now: datetime, fetch: Callable[[str], dict[str, Any]]
) -> Closes:
    """Finished days that every part has, from well before ``since``."""
    local = now.astimezone(NEW_YORK)
    symbols = [*WEIGHTS, CASH]
    query = {
        "symbols": ",".join(symbols),
        "timeframe": "1Day",
        "start": ((since or local.date()) - HISTORY).isoformat(),
        # The free plan doesn't give the last 15 minutes.
        "end": (now.astimezone(UTC) - timedelta(minutes=16)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": "10000",
        "adjustment": "all",
        "feed": "sip",
    }
    by_symbol: dict[str, dict[date, float]] = {s: {} for s in symbols}
    while True:
        page = fetch(URL + "?" + urllib.parse.urlencode(query))
        for symbol, bars in (page.get("bars") or {}).items():
            for bar in bars:
                opened = datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))
                by_symbol[symbol][opened.astimezone(NEW_YORK).date()] = float(bar["c"])
        if not page.get("next_page_token"):
            break
        query["page_token"] = page["next_page_token"]

    days = set.intersection(*(set(closes) for closes in by_symbol.values()))
    if (local.hour, local.minute) < CLOSED_BY:
        days.discard(local.date())
    if not days or local.date() - max(days) > MAX_AGE:
        last = max(days) if days else "ninguno"
        raise PriceError(f"Alpaca no trae precios recientes (último día completo: {last})")
    return {d: {s: by_symbol[s][d] for s in symbols} for d in sorted(days)}


def alpaca_fetch(key: str, secret: str) -> Callable[[str], dict[str, Any]]:
    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}

    def fetch(url: str) -> dict[str, Any]:
        for attempt in range(ATTEMPTS):
            try:
                request = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(request, timeout=60) as response:
                    return dict(json.load(response))
            except urllib.error.HTTPError as exc:
                if exc.code != 429 and exc.code < 500:
                    detail = exc.read().decode(errors="replace")[:200]
                    raise PriceError(f"Alpaca respondió {exc.code}: {detail}") from exc
            except (OSError, ValueError):
                pass  # timeouts, dropped connections and cut-off answers
            time.sleep(2**attempt)
        raise PriceError("Alpaca no responde")

    return fetch
