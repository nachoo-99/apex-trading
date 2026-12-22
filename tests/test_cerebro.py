"""The passive split: rules, prices and daily run."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from cerebro import __main__ as cli
from cerebro import engine
from cerebro.engine import CASH, PriceError, advance, new_state, rearm, target_weights
from cerebro.prices import daily_closes

START = date(2025, 1, 1)


def closes_from(**series: list[float]) -> engine.Closes:
    """One close per calendar day from START. Parts not given stay at 100."""
    size = len(next(iter(series.values())))
    full = {s: series.get(s, [100.0] * size) for s in (*engine.WEIGHTS, CASH)}
    return {START + timedelta(days=i): {s: full[s][i] for s in full} for i in range(size)}


def rising(size: int) -> list[float]:
    return [100 + i * 0.1 for i in range(size)]


def invested(size: int, tail: list[float]) -> tuple[engine.State, engine.Closes]:
    """A state that starts on day ``size`` and SPY prices that follow with ``tail``."""
    closes = closes_from(SPY=rising(size) + tail, IEF=rising(size + len(tail)))
    return new_state(START + timedelta(days=size - 1), 10_000), closes


def test_halves_only_the_parts_below_their_average():
    closes = closes_from(SPY=rising(220), IEF=rising(220)[::-1], GLD=rising(220))
    assert target_weights(closes, max(closes)) == {
        "SPY": 0.54, "IEF": 0.09, "GLD": 0.18, "BTC/USD": 0.05,
    }


def test_needs_200_closes():
    closes = closes_from(SPY=rising(199))
    with pytest.raises(PriceError):
        target_weights(closes, max(closes))


def test_buys_at_the_next_close_and_pays_the_cost():
    state, closes = invested(210, [121.0])
    advance(state, closes)
    # Gold and Bitcoin never moved, so they aren't above their average.
    cost = 10_000 * ((0.54 + 0.18 + 0.09) * 0.0005 + 0.05 * 0.0025)
    assert state.equity == pytest.approx(10_000 - cost)
    assert state.values["SPY"] / state.equity == pytest.approx(0.54)
    assert state.values[CASH] / state.equity == pytest.approx(0.14)


def test_trades_only_on_the_first_day_of_a_month():
    size = 210  # START + 210 days = 30 July
    state, closes = invested(size, rising(80)[:70])
    # Keep the moves small: only the calendar matters here.
    for i, day in enumerate(sorted(closes)[size:]):
        closes[day]["SPY"] = 121 + i * 0.1
    advance(state, closes)
    assert sorted({t["day"] for t in state.trades}) == [
        "2025-07-30", "2025-08-01", "2025-09-01", "2025-10-01",
    ]


def test_decision_ignores_the_price_it_trades_at():
    # SPY closes below its average the very day of the trade.
    state, closes = invested(210, [100.0])
    advance(state, closes)
    assert state.values["SPY"] / state.equity == pytest.approx(0.54)


def test_brake_sells_everything_at_the_next_close_and_stays_out():
    crash = [120.0, 98.0, 80.0, 66.0, 56.0, 56.0, 65.0] + [65.0] * 60
    state, closes = invested(212, crash)
    events = advance(state, closes)
    braked = next(d for d in state.days if d["drawdown"] >= engine.BRAKE_DRAWDOWN)
    sold = {t["day"] for t in state.trades if t["day"] > braked["day"]}
    assert sold == {(date.fromisoformat(braked["day"]) + timedelta(days=1)).isoformat()}
    assert state.braked
    assert state.values["SPY"] == 0
    assert state.values[CASH] == pytest.approx(state.equity)
    assert sum("FRENO" in e for e in events) == 1


def test_rearm_invests_again_without_tripping_on_the_old_peak():
    state, closes = invested(212, [120.0, 98.0, 80.0, 66.0, 56.0, 56.0])
    advance(state, closes)
    assert state.braked
    rearm(state)
    last = max(closes)
    closes[last + timedelta(days=1)] = dict(closes[last])
    advance(state, closes)
    assert not state.braked
    assert state.values["SPY"] > 0


def test_several_days_at_once_equal_one_by_one():
    _, closes = invested(210, [121 + i * 0.3 for i in range(50)])
    together = new_state(START + timedelta(days=209), 10_000)
    advance(together, closes)
    daily = new_state(START + timedelta(days=209), 10_000)
    for day in sorted(closes)[210:]:
        advance(daily, {d: c for d, c in closes.items() if d <= day})
    assert daily == together


def test_later_price_adjustments_do_not_change_the_money():
    # After a split Alpaca rescales the whole history.
    state, closes = invested(210, [121.0, 122.0])
    rescaled = {d: {**c, "SPY": c["SPY"] / 10} for d, c in closes.items()}
    plain, _ = invested(210, [])
    advance(plain, closes)
    advance(state, rescaled)
    assert state.equity == pytest.approx(plain.equity)


def test_adds_bitcoin_to_a_simulation_that_started_without_it():
    state, closes = invested(210, [121.0, 121.1])
    saved = state.to_dict()
    del saved["values"]["BTC/USD"]
    saved["rebalance_next"] = False
    state = engine.State.from_dict(saved)
    advance(state, closes)
    assert state.values["BTC/USD"] / state.equity == pytest.approx(0.05, rel=0.01)


def test_accepts_a_bitcoin_crash_that_would_be_impossible_for_a_fund():
    state, closes = invested(210, [121.0, 121.1])
    closes[max(closes)]["BTC/USD"] = 60.0
    advance(state, closes)
    assert state.last_day == max(closes).isoformat()


def test_rejects_an_impossible_price():
    state, closes = invested(210, [12.1])
    with pytest.raises(PriceError, match="SPY"):
        advance(state, closes)


# --- Prices ------------------------------------------------------------------


FUNDS = ("SPY", "IEF", "GLD", "BIL")


def bars(days: list[date], price: float = 100.0) -> list[dict]:
    return [{"t": f"{d}T05:00:00Z", "c": price} for d in days]


def hours(day: date, prices: dict[int, float]) -> list[dict]:
    """Bars by UTC hour. In December New York is five hours behind."""
    return [{"t": f"{day}T{hour:02}:00:00Z", "c": price} for hour, price in prices.items()]


def fake_alpaca(stock_pages: list[dict], bitcoin: list[dict]):
    pages = iter(stock_pages)

    def fetch(url):
        if "/crypto/" in url:
            return {"bars": {"BTC/USD": bitcoin}, "next_page_token": None}
        return next(pages)

    return fetch


def test_joins_pages_and_drops_unfinished_and_incomplete_days(monkeypatch):
    monkeypatch.setattr("cerebro.prices.PAUSE_SECONDS", 0)
    monday, tuesday, wednesday = (date(2026, 12, d) for d in (14, 15, 16))
    week = [monday, tuesday, wednesday]
    fetch = fake_alpaca(
        [
            {"bars": {"SPY": bars(week)}, "next_page_token": "x"},
            {"bars": {"IEF": bars(week), "GLD": bars(week), "BIL": bars([monday, wednesday])}},
        ],
        [bar for day in week for bar in hours(day, {20: 7.0})],
    )
    during_wednesday = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
    assert list(daily_closes(monday, during_wednesday, fetch)) == [monday]


def test_bitcoin_is_priced_when_the_stock_market_closes():
    monday, tuesday = date(2026, 12, 14), date(2026, 12, 15)
    fetch = fake_alpaca(
        [{"bars": {s: bars([monday, tuesday]) for s in FUNDS}}],
        # The hour that ends at 16:00 in New York starts at 20:00 UTC; on
        # Tuesday it is missing.
        hours(monday, {19: 1.0, 20: 2.0, 21: 3.0}) + hours(tuesday, {19: 4.0, 21: 5.0}),
    )
    closes = daily_closes(monday, datetime(2026, 12, 15, 22, 30, tzinfo=UTC), fetch)
    assert [c["BTC/USD"] for c in closes.values()] == [2.0, 4.0]


def test_old_prices_are_an_error():
    old = [date(2026, 12, 1)]
    fetch = fake_alpaca([{"bars": {s: bars(old) for s in FUNDS}}], hours(old[0], {20: 1.0}))
    with pytest.raises(PriceError, match="recientes"):
        daily_closes(None, datetime(2026, 12, 16, tzinfo=UTC), fetch)


# --- Daily run ---------------------------------------------------------------


@pytest.fixture
def daily_run(tmp_path, monkeypatch):
    """Runs the command with the prices in ``box`` and collects the messages."""
    box = {"closes": {}, "sent": []}

    def prices(*_):
        if isinstance(box["closes"], Exception):
            raise box["closes"]
        return box["closes"]

    monkeypatch.setattr(cli, "daily_closes", prices)
    monkeypatch.setattr(cli, "notify", lambda _env, text: box["sent"].append(text))
    (tmp_path / ".env").write_text("# claves\nALPACA_API_KEY=k\nALPACA_API_SECRET=s\n")
    state = tmp_path / "estado.json"

    def run(command="correr"):
        return cli.main([command, "--state", str(state), "--env", str(tmp_path / ".env")])

    return run, box, state


def test_starts_then_buys_then_has_nothing_to_do(daily_run, capsys):
    run, box, path = daily_run
    closes = closes_from(SPY=rising(211))
    box["closes"] = {d: c for d, c in closes.items() if d < max(closes)}
    assert run() == 0
    assert json.loads(path.read_text())["trades"] == []
    box["closes"] = closes
    assert run() == 0
    saved = path.read_text()
    assert json.loads(saved)["trades"]
    assert run() == 0
    assert path.read_text() == saved
    assert len(box["sent"]) == 2
    assert run("estado") == 0
    assert "sin plata real" in capsys.readouterr().out


def test_a_failure_warns_and_keeps_the_last_good_state(daily_run):
    run, box, path = daily_run
    box["closes"] = closes_from(SPY=rising(210))
    run()
    saved = path.read_text()
    box["closes"] = PriceError("Alpaca no responde")
    assert run() == 1
    assert path.read_text() == saved
    assert "Alpaca no responde" in box["sent"][-1]


def test_rearm_is_refused_when_the_brake_is_off(daily_run):
    run, box, _ = daily_run
    box["closes"] = closes_from(SPY=rising(210))
    run()
    with pytest.raises(SystemExit):
        run("rearmar")
