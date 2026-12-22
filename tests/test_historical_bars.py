"""Warm-up bars must be the latest ones, oldest first."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from config.settings import get_settings
from connectors.alpaca import AlpacaConnector

pytest.importorskip("alpaca")


async def test_warmup_uses_the_latest_bars(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    week = [
        SimpleNamespace(
            timestamp=now - timedelta(minutes=500 - i),
            open=i, high=i, low=i, close=i, volume=1,
        )
        for i in range(1, 501)
    ]

    class FakeClient:
        """Orders and truncates like Alpaca's API: ascending unless told."""

        def __init__(self, **_: object) -> None: ...

        def get_stock_bars(self, req: object) -> SimpleNamespace:
            newest_first = getattr(req.sort, "value", None) == "desc"  # type: ignore[attr-defined]
            bars = week[::-1] if newest_first else week
            return SimpleNamespace(data={"AAPL": bars[: req.limit]})  # type: ignore[attr-defined]

    monkeypatch.setattr("alpaca.data.historical.StockHistoricalDataClient", FakeClient)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    get_settings.cache_clear()
    try:
        bars = await AlpacaConnector(settings=get_settings()).get_historical_bars("AAPL", limit=80)
    finally:
        get_settings.cache_clear()

    assert [int(b.close) for b in bars] == list(range(421, 501))
