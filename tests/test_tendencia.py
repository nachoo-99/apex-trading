"""The trend strategy: signal, steps, drawdown insurance and daily run."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from cerebro import __main__ as cli
from cerebro import engine, trend
from cerebro.engine import CASH, PriceError, new_state
from cerebro.prices import daily_closes

START = date(2025, 1, 1)
NEEDED = trend.LOOKBACK + trend.STEPS


def closes_from(**series: list[float]) -> engine.Closes:
    """One close per calendar day from START. Parts not given stay at 100."""
    size = len(next(iter(series.values())))
    full = {s: series.get(s, [100.0] * size) for s in (*engine.WEIGHTS, CASH)}
    return {START + timedelta(days=i): {s: full[s][i] for s in full} for i in range(size)}


def rising(size: int) -> list[float]:
    return [100 + i * 0.1 for i in range(size)]


def replay(closes: engine.Closes, first: int = NEEDED - 1) -> engine.State:
    state = new_state(START + timedelta(days=first), 10_000)
    trend.advance(state, closes)
    return state


def test_holds_what_rose_and_nothing_of_what_fell():
    closes = closes_from(SPY=rising(NEEDED), GLD=rising(NEEDED)[::-1])
    weights = trend.target_weights(closes, max(closes))
    assert weights == {"SPY": 0.54, "IEF": 0, "GLD": 0, "BTC/USD": 0}


def test_enters_in_steps_as_signals_turn():
    # Above its price of 250 sessions ago only in the last 10 days.
    closes = closes_from(SPY=[100.0] * (NEEDED - 10) + [101.0] * 10)
    assert trend.target_weights(closes, max(closes))["SPY"] == pytest.approx(0.54 * 10 / 25)


def test_needs_the_whole_history():
    closes = closes_from(SPY=rising(NEEDED - 1))
    with pytest.raises(PriceError):
        trend.target_weights(closes, max(closes))


def test_the_prices_downloaded_cover_the_history_needed():
    asked = []

    def fetch(url):
        asked.append(url)
        return {"bars": {}}

    now = datetime(2026, 12, 22, 23, tzinfo=UTC)
    with pytest.raises(PriceError):
        daily_closes(None, now, fetch)
    start = date.fromisoformat(asked[0].split("start=")[1][:10])
    weekdays = sum(
        (start + timedelta(days=i)).weekday() < 5 for i in range((now.date() - start).days)
    )
    holidays = 20
    assert weekdays - holidays >= NEEDED


def test_insurance_starts_near_12_percent_and_ends_at_the_limit():
    assert trend.insurance(0.0) == trend.insurance(0.12) == 1
    assert 0 < trend.insurance(0.25) < trend.insurance(0.15) < 1
    assert trend.insurance(0.30) == trend.insurance(0.40) == 0


def test_a_slow_crash_shrinks_the_position_and_never_reaches_the_limit():
    # Everything falls 2% a day for a month while the signal is still up.
    crash = [300.0 * 0.98**i for i in range(30)]
    prices = [100 + i * 0.7 for i in range(NEEDED)] + crash
    state = replay(closes_from(SPY=prices, IEF=prices, GLD=prices, **{"BTC/USD": prices}))
    assert max(d["drawdown"] for d in state.days) < trend.BRAKE_DRAWDOWN
    assert state.values["SPY"] / state.equity < 0.4
    assert not state.braked


def test_a_sudden_crash_past_the_limit_stops_it_until_rearmed():
    up = rising(NEEDED)
    tail = [up[-1], up[-1] * 0.8, up[-1] * 0.64, up[-1] * 0.52, up[-1] * 0.52]
    prices = up + tail
    closes = closes_from(SPY=prices, IEF=prices, GLD=prices, **{"BTC/USD": prices})
    state = replay(closes)
    assert state.braked
    assert state.values[CASH] == pytest.approx(state.equity)
    engine.rearm(state)
    assert trend.insurance(state.drawdown) == 1
    closes[max(closes) + timedelta(days=1)] = dict(closes[max(closes)])
    trend.advance(state, closes)
    assert not state.braked


def test_never_spends_more_than_it_has():
    prices = rising(NEEDED + 60)
    state = replay(closes_from(SPY=prices, IEF=prices, GLD=prices, **{"BTC/USD": prices}))
    assert state.values[CASH] >= 0
    assert state.values["SPY"] / state.equity == pytest.approx(0.54, abs=0.01)
    paid = sum(t["amount"] * engine.COST[t["symbol"]] for t in state.trades)
    gain = sum(state.values.values()) - 10_000
    assert 0 < paid < gain


def test_ignores_small_differences():
    prices = rising(NEEDED + 60)
    state = replay(closes_from(SPY=prices))
    assert {t["day"] for t in state.trades} == {(START + timedelta(days=NEEDED)).isoformat()}


def test_decision_ignores_the_price_it_trades_at():
    # The day it buys, stocks close below their price of a year ago.
    state = replay(closes_from(SPY=[*rising(NEEDED), 101.0]))
    assert state.values["SPY"] / state.equity == pytest.approx(0.54, abs=0.001)


def test_several_days_at_once_equal_one_by_one():
    closes = closes_from(SPY=[*rising(NEEDED), *rising(NEEDED)[::-1][:60]])
    daily = new_state(START + timedelta(days=NEEDED - 1), 10_000)
    for day in sorted(closes)[NEEDED:]:
        trend.advance(daily, {d: c for d, c in closes.items() if d <= day})
    assert daily == replay(closes)


def test_runs_beside_the_split_and_compares_with_it(tmp_path, monkeypatch, capsys):
    closes = closes_from(SPY=rising(NEEDED + 6))
    until = {"day": NEEDED - 3}
    monkeypatch.setattr(
        cli, "daily_closes", lambda *_: dict(sorted(closes.items())[: until["day"]])
    )
    env, split, own = tmp_path / ".env", tmp_path / "estado.json", tmp_path / "tendencia.json"
    env.write_text("")
    files = ["--state", str(split), "--env", str(env)]
    trend_files = ["--rules", "tendencia", "--state", str(own), "--env", str(env)]
    # The split starts first; the trend needs three more days of history.
    assert cli.main(["correr", *files]) == 0
    assert cli.main(["correr", *trend_files]) == 1
    assert not own.exists()
    for last in (NEEDED, NEEDED + 6):
        until["day"] = last
        assert cli.main(["correr", *files]) == 0
        assert cli.main(["correr", *trend_files]) == 0
    capsys.readouterr()
    assert cli.main(["estado", *trend_files, "--versus", str(split)]) == 0
    shown = capsys.readouterr().out
    other, days = cli.load(split), cli.load(own).days
    before = next(d["equity"] for d in reversed(other.days) if d["day"] < days[0]["day"])
    assert "Tendencia: simulación" in shown
    assert f"El cerebro, en esos mismos días: {other.equity / before - 1:+.1%}" in shown
    # Without the other simulation it says nothing about it.
    assert cli.main(["estado", *trend_files, "--versus", str(tmp_path / "no.json")]) == 0
    assert "en esos mismos días" not in capsys.readouterr().out
