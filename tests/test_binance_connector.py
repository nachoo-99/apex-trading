"""Binance connector on its own, against a fake exchange."""

from __future__ import annotations

import json
import time
from decimal import Decimal as D
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from config import get_settings
from config.settings import BinanceConfig
from connectors import (
    AuthenticationError,
    ConnectorError,
    OrderRejectedError,
    RateLimitedError,
    RetryPolicy,
    build_connector,
)
from connectors.binance import BinanceConnector
from models import Order, OrderStatus, OrderType, Side
from tests.fake_binance import KEY, SECRET, FakeBinance


def crypto_settings(monkeypatch: pytest.MonkeyPatch, **update: Any) -> Any:
    monkeypatch.setenv("APEX_PROFILE", "binance-demo")
    get_settings.cache_clear()
    try:
        cfg = get_settings()
    finally:
        monkeypatch.delenv("APEX_PROFILE")
        get_settings.cache_clear()
    return cfg.model_copy(
        update={
            "dry_run": False,
            "binance_api_key": SecretStr(KEY),
            "binance_api_secret": SecretStr(SECRET),
            **update,
        }
    )


async def connect(cfg: Any, exchange: FakeBinance, **kwargs: Any) -> BinanceConnector:
    connector = BinanceConnector(
        settings=cfg,
        transport=exchange.transport(),
        retry=RetryPolicy(max_attempts=4, initial_backoff_seconds=0, max_backoff_seconds=0),
        **kwargs,
    )
    await connector.connect()
    return connector


@pytest.fixture
def cfg(monkeypatch: pytest.MonkeyPatch) -> Any:
    return crypto_settings(monkeypatch)


@pytest.fixture
def exchange() -> FakeBinance:
    return FakeBinance()


def market(side: Side, qty: str, symbol: str = "BTCUSDT") -> Order:
    return Order(symbol=symbol, side=side, order_type=OrderType.MARKET, quantity=D(qty))


def test_profile_selects_the_demo_and_only_simulated_environments_exist(cfg: Any) -> None:
    connector = build_connector(cfg)
    assert isinstance(connector, BinanceConnector)
    assert connector._rest_url == "https://demo-api.binance.com"
    assert cfg.risk == get_settings().risk  # the rest comes from settings.yaml
    with pytest.raises(ValidationError):
        BinanceConfig(environment="live")  # type: ignore[arg-type]


def test_unknown_profile_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APEX_PROFILE", "../settings")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="unknown APEX_PROFILE"):
        get_settings()


async def test_missing_keys(monkeypatch: pytest.MonkeyPatch, exchange: FakeBinance) -> None:
    cfg = crypto_settings(monkeypatch, binance_api_key=SecretStr(""))
    with pytest.raises(AuthenticationError):
        await connect(cfg, exchange)


async def test_buy_reports_what_is_left_after_the_fee(cfg: Any, exchange: FakeBinance) -> None:
    connector = await connect(cfg, exchange)
    order = await connector.place_order(market(Side.BUY, "0.012345678"))
    # 0.01234 bought, 0.00001234 kept as fee, floored to the 0.00001 step.
    assert order.status == OrderStatus.FILLED
    assert order.filled_quantity == D("0.01232")
    assert order.average_fill_price == D("100000") / D("0.999")

    (position,) = await connector.get_positions()
    assert position.quantity == order.filled_quantity
    assert position.average_entry_price == pytest.approx(order.average_fill_price)

    sold = await connector.place_order(market(Side.SELL, str(position.quantity)))
    assert sold.average_fill_price == D("99900")
    assert await connector.get_positions() == []


async def test_coins_the_bot_did_not_buy_are_off_limits(cfg: Any, exchange: FakeBinance) -> None:
    exchange.order("BTCUSDT", "BUY", "0.05")
    exchange.free["ETH"] = D("3")  # a deposit: no trade behind it
    connector = await connect(cfg, exchange)
    assert await connector.get_positions() == []
    assert (await connector.get_equity()).equity == exchange.free["USDT"]
    with pytest.raises(OrderRejectedError):
        await connector.place_order(market(Side.SELL, "0.01"))

    bought = await connector.place_order(market(Side.BUY, "0.01"))
    (position,) = await connector.get_positions()
    assert position.quantity == bought.filled_quantity
    with pytest.raises(OrderRejectedError):
        await connector.place_order(market(Side.SELL, "0.02"))


async def test_position_survives_a_restart(cfg: Any, exchange: FakeBinance) -> None:
    order = await (await connect(cfg, exchange)).place_order(market(Side.BUY, "0.01"))
    restarted = await connect(cfg, exchange)
    (position,) = await restarted.get_positions()
    assert position.quantity == order.filled_quantity
    found = await restarted.get_order_by_client_id(order.client_order_id)
    assert found is not None
    assert found.client_order_id == order.client_order_id
    assert found.filled_quantity == order.filled_quantity


async def test_position_shrinks_when_coins_are_withdrawn(cfg: Any, exchange: FakeBinance) -> None:
    connector = await connect(cfg, exchange)
    await connector.place_order(market(Side.BUY, "0.01"))
    exchange.free["BTC"] = D("0.004")
    (position,) = await connector.get_positions()
    assert position.quantity == D("0.004")


async def test_long_trade_history_is_paged(
    cfg: Any, exchange: FakeBinance, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("connectors.binance._PAGE", 2)
    connector = await connect(cfg, exchange)
    for _ in range(5):
        exchange.order("BTCUSDT", "BUY", "0.001")
        await connector.place_order(market(Side.BUY, "0.002"))
    (position,) = await (await connect(cfg, exchange)).get_positions()
    assert position.quantity == 5 * D("0.00199")


async def test_lost_response_does_not_buy_twice(cfg: Any, exchange: FakeBinance) -> None:
    connector = await connect(cfg, exchange)
    exchange.lose_next_response = True
    order = await connector.place_order(market(Side.BUY, "0.01"))
    assert order.status == OrderStatus.FILLED
    assert len(exchange.orders) == 1


async def test_trades_that_arrive_late(cfg: Any, exchange: FakeBinance) -> None:
    connector = await connect(cfg, exchange)
    exchange.hide_trades = 2
    order = await connector.place_order(market(Side.BUY, "0.01"))
    assert order.filled_quantity == D("0.00999")
    assert len(exchange.orders) == 1


async def test_fee_paid_in_bnb(cfg: Any, exchange: FakeBinance) -> None:
    exchange.prices["BNBUSDT"] = D("1000")
    connector = await connect(cfg, exchange)
    order = market(Side.BUY, "0.01")
    exchange.order("BTCUSDT", "BUY", "0.01", cid=f"apx-{order.client_order_id.hex}")
    exchange.trades[-1] |= {"commission": "0.00075", "commissionAsset": "BNB"}
    found = await connector.get_order_by_client_id(order.client_order_id)
    assert found is not None
    assert found.filled_quantity == D("0.01")
    assert found.average_fill_price == D("100075")


async def test_stop_rests_and_can_be_cancelled(cfg: Any, exchange: FakeBinance) -> None:
    connector = await connect(cfg, exchange)
    await connector.place_order(market(Side.BUY, "0.01"))
    stop = await connector.place_order(
        Order(
            symbol="BTCUSDT",
            side=Side.SELL,
            order_type=OrderType.STOP,
            quantity=D("0.00999"),
            stop_price=D("98000.017"),
        )
    )
    assert stop.status == OrderStatus.SUBMITTED
    assert exchange.orders[-1]["stopPrice"] == "98000.01"
    assert stop.broker_order_id is not None
    assert await connector.cancel_order(stop.broker_order_id) is True
    assert await connector.cancel_order(stop.broker_order_id) is False
    found = await connector.get_order_by_client_id(stop.client_order_id)
    assert found is not None
    assert found.status == OrderStatus.CANCELLED


@pytest.mark.parametrize(
    ("status", "body", "error", "text"),
    [
        (401, {"code": -2015, "msg": "Invalid API-key"}, AuthenticationError, "API key"),
        (451, {"code": 0, "msg": "restricted"}, AuthenticationError, "another region"),
    ],
)
async def test_errors_that_retrying_cannot_fix(
    cfg: Any, exchange: FakeBinance, status: int, body: Any, error: type[Exception], text: str
) -> None:
    connector = await connect(cfg, exchange)
    calls = len(exchange.calls)
    exchange.fail_with = [httpx.Response(status, json=body)]
    with pytest.raises(error, match=text):
        await connector.get_equity()
    assert len(exchange.calls) == calls + 1


async def test_rate_limit_stops_all_requests(cfg: Any, exchange: FakeBinance) -> None:
    connector = await connect(cfg, exchange)
    calls = len(exchange.calls)
    exchange.fail_with = [httpx.Response(429, headers={"Retry-After": "30"})]
    with pytest.raises(RateLimitedError):
        await connector.get_equity()
    assert len(exchange.calls) == calls + 1


async def test_clock_drift_is_corrected(cfg: Any, exchange: FakeBinance) -> None:
    connector = await connect(cfg, exchange)
    connector._clock_offset_ms = 60_000
    exchange.fail_with = [httpx.Response(400, json={"code": -1021, "msg": "ahead"})]
    await connector.get_equity()
    assert abs(connector._clock_offset_ms) < 1000


async def test_bars_leave_out_the_open_minute(cfg: Any, exchange: FakeBinance) -> None:
    minute = int(time.time() // 60) * 60_000
    exchange.klines = [
        [start, "1", "4", "0.5", str(i), "9", start + 59_999, "9", 7, "0", "0", "0"]
        for i, start in enumerate((minute - 120_000, minute - 60_000, minute), 1)
    ]
    connector = await connect(cfg, exchange)
    bars = await connector.get_historical_bars("BTCUSDT", limit=2)
    assert [b.close for b in bars] == [D(1), D(2)]
    assert bars[0].bucket_end == bars[1].bucket_start
    assert bars[0].volume == 7


async def test_stream_reconnects(cfg: Any, exchange: FakeBinance) -> None:
    def ticker(price: str) -> str:
        data = {"e": "24hrTicker", "E": 1_700_000_000_000, "s": "BTCUSDT"}
        return json.dumps({"stream": "x", "data": data | {"b": price, "a": price, "c": price}})

    urls: list[str] = []

    class Socket:
        def __init__(self, url: str) -> None:
            urls.append(url)
            self.messages = [ticker(str(len(urls))), ticker("0")]

        async def __aenter__(self) -> Socket:
            return self

        async def __aexit__(self, *_: object) -> None: ...

        async def recv(self) -> str:
            if not self.messages:
                raise OSError("closed after 24 hours")
            return self.messages.pop(0)

    connector = await connect(cfg, exchange, ws_connect=Socket)
    stream = connector.stream_prices(["BTCUSDT", "ETHUSDT"])
    assert [(await anext(stream)).bid for _ in range(2)] == [D(1), D(2)]
    assert urls[0] == (
        "wss://demo-stream.binance.com/stream?streams=btcusdt@ticker/ethusdt@ticker"
    )


async def test_unreachable(cfg: Any, exchange: FakeBinance) -> None:
    exchange.down = True
    with pytest.raises(ConnectorError, match="unreachable"):
        await connect(cfg, exchange)
