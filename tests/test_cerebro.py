"""The account: its rules, its insurance, prices and daily run."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from cerebro import __main__ as cli
from cerebro import engine
from cerebro.engine import CASH, PriceError, advance, new_state, rearm, target_weights
from cerebro.prices import daily_closes

START = date(2024, 10, 28)
NEEDED = engine.HISTORY_DAYS  # START + 275 days = 30 July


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


def everything(prices: list[float]) -> tuple[engine.State, engine.Closes]:
    """Every part follows the same prices, and the account starts when it has the history."""
    closes = closes_from(**dict.fromkeys(engine.WEIGHTS, prices))
    return new_state(START + timedelta(days=NEEDED - 1), 10_000), closes


# --- What each rule asks for ---------------------------------------------------


def test_the_split_halves_only_the_parts_below_their_average():
    closes = closes_from(SPY=rising(NEEDED), IEF=rising(NEEDED)[::-1], GLD=rising(NEEDED))
    assert engine.ask_rules(closes, max(closes))["reparto"] == {
        "SPY": 0.54,
        "IEF": 0.09,
        "GLD": 0.18,
        "BTC/USD": 0.05,
    }


def test_the_trend_holds_what_rose_and_nothing_of_what_fell():
    closes = closes_from(SPY=rising(NEEDED), GLD=rising(NEEDED)[::-1])
    assert engine.ask_rules(closes, max(closes))["tendencia"] == {
        "SPY": 0.54,
        "IEF": 0,
        "GLD": 0,
        "BTC/USD": 0,
    }


def test_the_trend_enters_in_steps():
    # Above its price of 250 sessions ago only in the last 10 days.
    closes = closes_from(SPY=[100.0] * (NEEDED - 10) + [101.0] * 10)
    trend = engine.ask_rules(closes, max(closes))["tendencia"]
    assert trend["SPY"] == pytest.approx(0.54 * 10 / 25)


def test_one_account_adds_up_the_share_of_each_rule():
    assert sum(engine.SHARES.values()) == 1
    assert set(engine.SHARES) == set(engine.RULES)
    closes = closes_from(SPY=rising(NEEDED), IEF=rising(NEEDED)[::-1])
    weights = target_weights(closes, max(closes))
    assert weights["SPY"] == pytest.approx(0.54)
    assert weights["IEF"] == pytest.approx(0.045)  # half of a half, and nothing


def test_needs_the_whole_history():
    closes = closes_from(SPY=rising(NEEDED - 1))
    with pytest.raises(PriceError):
        target_weights(closes, max(closes))


def test_the_prices_downloaded_cover_that_history():
    asked = []

    def fetch(url):
        asked.append(url)
        return {"bars": {}}

    now = datetime(2026, 12, 22, 23, tzinfo=UTC)
    with pytest.raises(PriceError):
        daily_closes(None, now, fetch)
    start = date.fromisoformat(asked[0].split("start=")[1][:10])
    days = [start + timedelta(days=i) for i in range((now.date() - start).days)]
    holidays = 20
    assert sum(d.weekday() < 5 for d in days) - holidays >= NEEDED


# --- What the account does -----------------------------------------------------


def test_buys_at_the_next_close_and_pays_the_cost():
    state, closes = invested(NEEDED, [127.5])
    advance(state, closes)
    # Gold and Bitcoin never moved: half from the split, nothing from the trend.
    weights = {"SPY": 0.54, "IEF": 0.18, "GLD": 0.045, "BTC/USD": 0.025}
    cost = 10_000 * sum(w * engine.COST[s] for s, w in weights.items())
    assert state.equity == pytest.approx(10_000 - cost)
    for symbol, weight in weights.items():
        assert state.values[symbol] == pytest.approx(10_000 * weight)


def test_the_split_only_changes_its_mind_on_a_new_month():
    # From 30 July, SPY falls under its average but not under its price of a year ago.
    state, closes = invested(NEEDED, [110.0] * 10)
    advance(state, {d: c for d, c in closes.items() if d <= date(2025, 7, 31)})
    assert state.asked["reparto"]["SPY"] == 0.54
    advance(state, closes)
    assert state.asked["reparto"]["SPY"] == 0.27
    sold = [t["day"] for t in state.trades if t["symbol"] == "SPY" and t["amount"] < 0]
    assert sold[0] == "2025-08-01"


def test_ignores_small_differences():
    state, closes = invested(NEEDED, [127.5 + i * 0.1 for i in range(60)])
    advance(state, closes)
    assert {t["day"] for t in state.trades} == {"2025-07-30"}


def test_never_spends_more_than_it_has():
    state, closes = everything(rising(NEEDED + 60))
    advance(state, closes)
    assert state.values[CASH] >= 0
    assert state.values["SPY"] / state.equity == pytest.approx(0.54, abs=0.01)


def test_decision_ignores_the_price_it_trades_at():
    # The day it buys, SPY closes under its average and its price of a year ago.
    state, closes = invested(NEEDED, [101.0])
    advance(state, closes)
    assert state.values["SPY"] / state.equity == pytest.approx(0.54, abs=0.001)


def test_insurance_starts_near_12_percent_and_ends_at_the_limit():
    assert engine.insurance(0.0) == engine.insurance(0.11) == 1
    assert 0 < engine.insurance(0.25) < engine.insurance(0.15) < 1
    assert engine.insurance(0.30) == engine.insurance(0.40) == 0


def test_a_slow_crash_shrinks_the_account_and_stays_over_the_limit():
    # Falls 2% a day for a month while the trend is still up.
    top = [100 + i * 0.7 for i in range(NEEDED)]
    state, closes = everything(top + [top[-1] * 0.98**i for i in range(30)])
    advance(state, closes)
    assert 0.12 < max(d["drawdown"] for d in state.days) < engine.BRAKE_DRAWDOWN
    assert state.values["SPY"] / state.equity < 0.4
    assert not state.braked


def crash() -> tuple[engine.State, engine.Closes]:
    top = rising(NEEDED)
    return everything(top + [top[-1] * x for x in (1, 0.8, 0.64, 0.5, 0.5)])


def test_a_sudden_crash_past_the_limit_sells_everything_and_stays_out():
    state, closes = crash()
    events = advance(state, closes)
    assert state.braked
    assert state.values[CASH] == pytest.approx(state.equity)
    assert sum("FRENO" in e for e in events) == 1


def test_rearm_invests_again_without_tripping_on_the_old_peak():
    state, closes = crash()
    advance(state, closes)
    rearm(state)
    closes[max(closes) + timedelta(days=1)] = dict(closes[max(closes)])
    advance(state, closes)
    assert not state.braked
    assert state.values["SPY"] > 0


def test_several_days_at_once_equal_one_by_one():
    together, closes = invested(NEEDED, rising(NEEDED)[::-1][:60])
    daily, _ = invested(NEEDED, [])
    advance(together, closes)
    for day in sorted(closes)[NEEDED:]:
        advance(daily, {d: c for d, c in closes.items() if d <= day})
    assert daily == together


def test_later_price_adjustments_do_not_change_the_money():
    # After a split Alpaca rescales the whole history.
    state, closes = invested(NEEDED, [127.5, 128.0])
    rescaled = {d: {**c, "SPY": c["SPY"] / 10} for d, c in closes.items()}
    plain, _ = invested(NEEDED, [])
    advance(plain, closes)
    advance(state, rescaled)
    assert state.equity == pytest.approx(plain.equity)


def test_goes_on_from_the_account_saved_before_it_had_two_rules():
    # What the server has on 2026-12-22: started, nothing bought yet.
    state, closes = invested(NEEDED, [127.5])
    saved = state.to_dict()
    del saved["asked"], saved["stances"]
    old = engine.State.from_dict(saved)
    advance(old, closes)
    advance(state, closes)
    assert old == state


def test_goes_on_from_an_account_that_had_already_bought():
    state, closes = invested(NEEDED, [127.5, 127.6])
    first_day = {d: c for d, c in closes.items() if d < max(closes)}
    advance(state, first_day)
    saved = state.to_dict()
    del saved["asked"], saved["stances"]
    old = engine.State.from_dict(saved)
    advance(old, closes)
    assert set(old.asked) == set(engine.RULES)


def test_adds_bitcoin_to_a_simulation_that_started_without_it():
    state, closes = invested(NEEDED, [127.5, 127.6])
    saved = state.to_dict()
    del saved["values"]["BTC/USD"]
    saved["rebalance_next"] = False
    state = engine.State.from_dict(saved)
    advance(state, closes)
    assert state.values["BTC/USD"] / state.equity == pytest.approx(0.025, rel=0.01)


def test_accepts_a_bitcoin_crash_that_would_be_impossible_for_a_fund():
    state, closes = invested(NEEDED, [127.5, 127.6])
    closes[max(closes)]["BTC/USD"] = 60.0
    advance(state, closes)
    assert state.last_day == max(closes).isoformat()


def test_rejects_an_impossible_price():
    state, closes = invested(NEEDED, [12.1])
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
    closes = closes_from(SPY=rising(NEEDED + 1))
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
    shown = capsys.readouterr().out
    assert "sin plata real" in shown
    assert "tendencia" not in shown
    assert run("detalle") == 0
    assert "tendencia (pesa 50%): 54% acciones" in capsys.readouterr().out


def test_a_failure_warns_and_keeps_the_last_good_state(daily_run):
    run, box, path = daily_run
    box["closes"] = closes_from(SPY=rising(NEEDED))
    run()
    saved = path.read_text()
    box["closes"] = PriceError("Alpaca no responde")
    assert run() == 1
    assert path.read_text() == saved
    assert "Alpaca no responde" in box["sent"][-1]


def test_rearm_is_refused_when_the_brake_is_off(daily_run):
    run, box, _ = daily_run
    box["closes"] = closes_from(SPY=rising(NEEDED))
    run()
    with pytest.raises(SystemExit):
        run("rearmar")


def test_the_risky_level_has_twice_the_bitcoin_and_the_same_rest():
    normal, risky = engine.LEVELS[engine.NORMAL], engine.LEVELS[engine.RISKY]
    assert risky[engine.CRYPTO] == 2 * normal[engine.CRYPTO]
    assert sum(risky.values()) == pytest.approx(1)
    rest = [risky[s] / normal[s] for s in normal if s != engine.CRYPTO]
    assert rest == pytest.approx([rest[0]] * 3)


def test_changing_the_level_keeps_the_account():
    prices = [100 + i * 0.1 for i in range(engine.HISTORY_DAYS + 3)]
    closes = closes_from(**dict.fromkeys(engine.WEIGHTS, prices))
    days = sorted(closes)
    state = new_state(days[-4], 10_000)
    advance(state, {d: closes[d] for d in days[:-2]})
    before, history = state.equity, len(state.days)
    assert state.values[engine.CRYPTO] / state.equity == pytest.approx(0.10, abs=0.001)
    engine.set_level(state, engine.RISKY)
    assert (state.equity, len(state.days)) == (before, history)
    advance(state, closes)
    assert state.values[engine.CRYPTO] / state.equity == pytest.approx(0.20, abs=0.001)
    assert state.level_changes == [{"day": days[-3].isoformat(), "level": engine.RISKY}]
    engine.set_level(state, engine.RISKY)
    assert len(state.level_changes) == 1


def test_an_account_saved_before_the_levels_stays_the_same():
    old = new_state(date(2026, 12, 24), 10_000).to_dict()
    del old["level"], old["level_changes"]
    assert engine.State.from_dict(old).level == engine.NORMAL


def test_the_command_changes_both_accounts(tmp_path, capsys):
    path = tmp_path / "estado.json"
    for name in ("estado.json", "practica.json"):
        cli.save(tmp_path / name, new_state(date(2026, 12, 24), 10_000))
    assert cli.main(["riesgo", "arriesgado", "--state", str(path)]) == 0
    assert cli.load(path).level == cli.load(tmp_path / "practica.json").level == engine.RISKY
    cli.main(["estado", "--state", str(path)])
    assert "Nivel de riesgo: arriesgado" in capsys.readouterr().out
