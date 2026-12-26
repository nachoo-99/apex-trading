"""Daily closes from Alpaca. It only reads."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from cerebro.engine import CASH, CRYPTO, WEIGHTS, Closes, PriceError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

STOCKS_URL = "https://data.alpaca.markets/v2/stocks/bars"
CRYPTO_URL = "https://data.alpaca.markets/v1beta3/crypto/us/bars"
NEW_YORK = ZoneInfo("America/New_York")
STOCK_CLOSE_HOUR = 16
CLOSED_BY = (16, 30)  # a day's bar is still changing before this
HISTORY = timedelta(days=450)  # enough for the 275 closes the rules need
MAX_AGE = timedelta(days=5)  # longer than any holiday weekend
PAUSE_SECONDS = 0.2  # the running bot uses the same keys and the same quota
ATTEMPTS = 5


def daily_closes(
    since: date | None, now: datetime, fetch: Callable[[str], dict[str, Any]]
) -> Closes:
    """Finished stock-market days that every part has, from well before ``since``."""
    local = now.astimezone(NEW_YORK)
    query = {
        "start": ((since or local.date()) - HISTORY).isoformat(),
        # The free plan doesn't give the last 15 minutes.
        "end": (now.astimezone(UTC) - timedelta(minutes=16)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": "10000",
    }
    funds = [s for s in (*WEIGHTS, CASH) if s != CRYPTO]
    # Adjusted, or every dividend and split would look like a loss.
    stock_query = {"timeframe": "1Day", "adjustment": "all", "feed": "sip"}
    prices: dict[str, dict[date, float]] = {s: {} for s in (*funds, CRYPTO)}
    for symbol, opened, bar in _bars(STOCKS_URL, funds, query | stock_query, fetch):
        prices[symbol][opened.date()] = float(bar["c"])
    # Bitcoin never closes: take its price when the stock market does. Bars come
    # in order, so a missing hour leaves the previous one of that day.
    for symbol, opened, bar in _bars(CRYPTO_URL, [CRYPTO], query | {"timeframe": "1Hour"}, fetch):
        if opened.hour < STOCK_CLOSE_HOUR:
            prices[symbol][opened.date()] = float(bar["c"])

    days = set.intersection(*(set(closes) for closes in prices.values()))
    if (local.hour, local.minute) < CLOSED_BY:
        days.discard(local.date())
    if not days or local.date() - max(days) > MAX_AGE:
        last = max(days) if days else "ninguno"
        raise PriceError(f"Alpaca no trae precios recientes (último día completo: {last})")
    return {d: {s: prices[s][d] for s in prices} for d in sorted(days)}


def daily_bars(
    symbols: list[str],
    since: date,
    now: datetime,
    fetch: Callable[[str], dict[str, Any]],
    adjustment: str = "all",
) -> dict[str, dict[date, dict[str, float]]]:
    """Open, high, low, close and volume (``o h l c v``) of finished days, by symbol."""
    local = now.astimezone(NEW_YORK)
    query = {
        "start": since.isoformat(),
        "end": (now.astimezone(UTC) - timedelta(minutes=16)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "limit": "10000",
        "timeframe": "1Day",
        "adjustment": adjustment,
        "feed": "sip",
    }
    found: dict[str, dict[date, dict[str, float]]] = {s: {} for s in symbols}
    for symbol, opened, bar in _bars(STOCKS_URL, symbols, query, fetch):
        if opened.date() < local.date() or (local.hour, local.minute) >= CLOSED_BY:
            found[symbol][opened.date()] = {k: float(bar[k]) for k in "ohlcv"}
    return found


def _bars(
    url: str, symbols: list[str], query: dict[str, str], fetch: Callable[[str], dict[str, Any]]
) -> Iterator[tuple[str, datetime, dict[str, Any]]]:
    """Symbol, New York opening time and prices of every bar, page by page."""
    query = query | {"symbols": ",".join(symbols)}
    while True:
        page = fetch(url + "?" + urllib.parse.urlencode(query))
        for symbol, bars in (page.get("bars") or {}).items():
            for bar in bars:
                opened = datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))
                yield symbol, opened.astimezone(NEW_YORK), bar
        if not page.get("next_page_token"):
            return
        query["page_token"] = page["next_page_token"]
        time.sleep(PAUSE_SECONDS)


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
