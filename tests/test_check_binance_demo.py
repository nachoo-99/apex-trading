"""The demo check must report honestly and never leave anything open."""

from __future__ import annotations

import json
import time
from decimal import Decimal as D
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from config import get_settings
from connectors.base import RetryPolicy
from connectors.binance import BinanceConnector
from scripts.check_binance_demo import KEYS_REJECTED, DemoCheck
from tests.fake_binance import KEY, SECRET, FakeBinance


@pytest.fixture
def exchange() -> FakeBinance:
    fake = FakeBinance()
    minute = int(time.time()) // 60 * 60_000
    fake.klines = [
        [t, "1", "1", "1", "1", "1", t + 59_999, "1", 5]
        for t in range(minute - 60 * 60_000, minute + 1, 60_000)
    ]
    return fake


@pytest.fixture
def check(monkeypatch: pytest.MonkeyPatch, exchange: FakeBinance) -> Any:
    monkeypatch.setenv("APEX_PROFILE", "binance-demo")
    get_settings.cache_clear()
    cfg = get_settings().model_copy(
        update={"binance_api_key": SecretStr(KEY), "binance_api_secret": SecretStr(SECRET)}
    )
    get_settings.cache_clear()

    class Socket:
        def __init__(self, _: str) -> None: ...

        async def __aenter__(self) -> Socket:
            return self

        async def __aexit__(self, *_: object) -> None: ...

        async def recv(self) -> str:
            price = str(exchange.prices["BTCUSDT"])
            tick = {"e": "24hrTicker", "s": "BTCUSDT", "b": price, "a": price, "c": price}
            return json.dumps({"data": tick | {"E": int(time.time() * 1000)}})

    def connector() -> BinanceConnector:
        return BinanceConnector(
            settings=cfg,
            retry=RetryPolicy(max_attempts=2, initial_backoff_seconds=0, max_backoff_seconds=0),
            transport=exchange.transport(),
            ws_connect=Socket,
        )

    return DemoCheck(connector, near_stop_seconds=0.03, poll_seconds=0.01)


def assert_flat(exchange: FakeBinance) -> None:
    assert not [o for o in exchange.orders if o["status"] == "NEW"]
    assert exchange.locked["BTC"] == 0
    assert exchange.free["BTC"] < D("0.00001")  # only the fee's dust


async def test_all_good(check: Any, exchange: FakeBinance) -> None:
    assert await check.run() == 0
    assert_flat(exchange)
    assert [o["type"] for o in exchange.orders] == ["MARKET", "STOP_LOSS", "STOP_LOSS", "MARKET"]


async def test_near_stop_triggers(
    check: Any, exchange: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    original = check._is_filled

    async def price_drops(order: Any) -> bool:
        exchange.set_price("BTCUSDT", "99000")
        return bool(await original(order))

    check._is_filled = price_drops
    assert await check.run() == 0
    assert "saltó solo" in capsys.readouterr().out
    assert_flat(exchange)
    assert len(exchange.orders) == 3


async def test_coins_that_were_there_stay(check: Any, exchange: FakeBinance) -> None:
    exchange.order("BTCUSDT", "BUY", "0.01")
    exchange.order("BTCUSDT", "BUY", "0.02", cid="apx-" + "0" * 32)
    before = exchange.free["BTC"]
    assert await check.run() == 0
    assert before <= exchange.free["BTC"] < before + D("0.00001")


async def test_stop_refused_sells_the_coins(
    check: Any, exchange: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    post = exchange._post_order

    def no_stops(params: dict[str, str]) -> httpx.Response:
        if params["type"] == "STOP_LOSS":
            return httpx.Response(400, json={"code": -1013, "msg": "no stops here"})
        return post(params)

    exchange._post_order = no_stops  # type: ignore[method-assign]
    assert await check.run() == 1
    assert "no stops here" in capsys.readouterr().out
    assert_flat(exchange)


async def test_failure_with_a_stop_resting_cancels_it(check: Any, exchange: FakeBinance) -> None:
    async def broken(*_: object) -> None:
        raise RuntimeError("boom")

    check._check_after_restart = broken
    assert await check.run() == 1
    assert_flat(exchange)


async def test_key_that_cannot_trade(
    check: Any, exchange: FakeBinance, capsys: pytest.CaptureFixture[str]
) -> None:
    exchange._post_order = lambda _: httpx.Response(  # type: ignore[method-assign]
        401, json={"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."}
    )
    assert await check.run() == 1
    assert "permiso de trading" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.Response(401, json={"code": -2015, "msg": "Invalid API-key"}), KEYS_REJECTED),
        (httpx.Response(451, text="restricted"), 1),
    ],
)
async def test_cannot_connect(
    check: Any, exchange: FakeBinance, response: httpx.Response, code: int
) -> None:
    exchange._get_account = lambda _: response  # type: ignore[method-assign]
    assert await check.run() == code
    assert not exchange.orders
