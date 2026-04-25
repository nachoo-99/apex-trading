"""Envelope codec round-trip tests.

The codec is the only way bytes re-enter our domain objects, so these
tests are the safety net for the stream layer.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from models import Quote, Signal, SignalAction
from streaming.codec import Envelope, decode_envelope, encode_envelope


def _quote() -> Quote:
    return Quote(
        symbol="aapl",
        bid=Decimal("100.01"),
        ask=Decimal("100.03"),
        timestamp=datetime(2026, 4, 20, 14, 30, tzinfo=timezone.utc),
    )


def _signal() -> Signal:
    return Signal(
        strategy_id="momentum_v1",
        symbol="MSFT",
        action=SignalAction.ENTER_LONG,
        confidence=0.75,
        target_price=Decimal("420.12"),
        features={"ema_fast": "400.5", "ema_slow": "395.2"},
    )


def test_quote_roundtrip() -> None:
    fields = encode_envelope("quote", _quote())
    assert fields["kind"] == "quote"
    assert fields["v"] == "1"
    decoded = decode_envelope(fields)
    assert isinstance(decoded.payload, Quote)
    assert decoded.payload.symbol == "AAPL"
    assert decoded.payload.ask == Decimal("100.03")


def test_signal_roundtrip_preserves_decimals() -> None:
    fields = encode_envelope("signal", _signal())
    decoded = decode_envelope(fields)
    assert isinstance(decoded.payload, Signal)
    assert decoded.payload.target_price == Decimal("420.12")
    assert decoded.payload.action == SignalAction.ENTER_LONG


def test_raw_envelope_accepts_dict() -> None:
    payload = {"symbol": "AAPL", "close": "102.50"}
    fields = encode_envelope("raw", payload)
    decoded = decode_envelope(fields)
    assert decoded.payload == payload


def test_unknown_kind_raises() -> None:
    with pytest.raises(ValueError):
        Envelope(kind="nope", payload={}).to_fields()
    with pytest.raises(ValueError):
        decode_envelope({"kind": "nope", "payload": "{}"})


def test_envelope_id_and_ts_populated() -> None:
    env = Envelope(kind="raw", payload={})
    assert env.id is not None
    fields = env.to_fields()
    assert "id" in fields
    assert fields["ts"].endswith("+00:00") or fields["ts"].endswith("Z")
