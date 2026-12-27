"""Money added later: it isn't a gain, hides no fall and changes no verdict."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from cerebro import __main__ as cli
from cerebro import bets, engine

START = date(2024, 10, 28)
SIZE = engine.HISTORY_DAYS


def account(tail: list[float]) -> tuple[engine.State, engine.Closes]:
    """Every part follows the same prices: they rise and then go on with ``tail``."""
    prices = [100 + i * 0.1 for i in range(SIZE)]
    prices += [prices[-1] * t for t in tail]
    names = (*engine.WEIGHTS, engine.CASH)
    closes = {START + timedelta(days=i): dict.fromkeys(names, p) for i, p in enumerate(prices)}
    return engine.new_state(START + timedelta(days=SIZE - 1), 10_000), closes


def day(n: int) -> str:
    return (START + timedelta(days=SIZE - 1 + n)).isoformat()


def test_a_deposit_is_not_a_gain():
    state, closes = account([1.0, 1.0, 1.0])
    state.coming = [{"day": day(1), "amount": 500.0, "who": "ana"}]
    alone, _ = account([])
    engine.advance(alone, closes)
    events = engine.advance(state, closes)
    assert any("entró un aporte de USD 500.00" in e for e in events)
    assert state.put_in == 10_500
    (entered,) = state.deposits
    assert (entered["day"], entered["entered"]) == (day(1), day(2))
    assert not state.coming
    # Nothing moved: only the cost of buying was lost.
    assert -20 < state.equity - state.put_in < 0
    assert state.benchmark == 10_500
    assert state.equity / state.units == pytest.approx(alone.equity, rel=1e-3)
    assert "Ganado:            USD -" in cli.summary(state)
    assert "Puesto:            USD 10,500.00" in cli.summary(state)


def test_it_is_invested_the_day_it_enters():
    state, closes = account([1.0, 1.0, 1.0])
    state.coming = [{"day": day(1), "amount": 100.0, "who": "ana"}]
    engine.advance(state, {d: c for d, c in closes.items() if d.isoformat() <= day(1)})
    before = state.values["SPY"]
    engine.advance(state, closes)
    assert state.values["SPY"] > before


def test_a_deposit_does_not_hide_a_fall():
    state, closes = account([1.0, 0.9, 0.85, 0.85])
    state.coming = [{"day": day(3), "amount": 5_000.0, "who": "ana"}]
    engine.advance(state, {d: c for d, c in closes.items() if d.isoformat() <= day(3)})
    fall = state.drawdown
    assert fall > 0.10
    engine.advance(state, closes)
    assert state.deposits
    assert state.drawdown == pytest.approx(fall, abs=0.002)
    assert engine.insurance(state.drawdown) == pytest.approx(engine.insurance(fall), abs=0.02)


def test_the_brake_stays_on():
    state, closes = account([1.0])
    state.values, state.braked, state.peak = state.values | {engine.CASH: 7_000.0}, True, 10_000.0
    state.coming = [{"day": day(0), "amount": 7_000.0, "who": "ana"}]
    engine.advance(state, closes)
    assert state.braked
    assert state.drawdown == pytest.approx(0.30)
    assert state.values["SPY"] == 0


def traded(units: float) -> dict:
    """The same losing trade in an account that deposits made ``units`` times bigger."""
    today = date(2026, 12, 23)
    state = engine.new_state(today, 10_000)
    state.trader = bets.new_trader(state)
    if units > 1:
        state.coming = [{"day": "2026-12-22", "amount": 10_000 * (units - 1), "who": "ana"}]
        engine.add_money(state, today)
    state.trader["orders"] = [
        {
            "symbol": "QQQ", "reason": "r", "wrong_if": "w", "stop": 95.0, "target": 110.0,
            "max_sessions": 5, "last": 100.0, "from": "2026-12-24", "rules": bets.VERSION,
        }
    ]  # fmt: skip
    later = today + timedelta(days=1)
    prices = {today: (100.0,) * 4, later: (100.0, 101.0, 94.0, 95.0)}
    bets.session(state, today, later, {"QQQ": prices})
    return state.trader


def test_the_verdict_on_the_model_is_the_same_with_deposits():
    plain, bigger = traded(1), traded(3)
    assert bigger["closed"][0]["dollars"] == pytest.approx(3 * plain["closed"][0]["dollars"])
    assert bigger["closed"][0]["gain"] == pytest.approx(plain["closed"][0]["gain"])
    assert bets.own_result(bigger) == pytest.approx(bets.own_result(plain))
    for trader in (plain, bigger):
        trader["closed"] *= bets.ENOUGH
    assert bets.verdict(bigger) == bets.verdict(plain)


def test_turned_on_after_a_deposit_its_limit_is_in_the_same_money():
    state = engine.new_state(START, 10_000)
    state.coming = [{"day": "2024-10-27", "amount": 10_000.0, "who": "ana"}]
    engine.add_money(state, START)
    assert bets.new_trader(state)["initial"] == pytest.approx(10_000)


@pytest.fixture
def run(tmp_path):
    path = tmp_path / "estado.json"
    env = tmp_path / ".env"
    env.write_text("")
    cli.save(path, engine.new_state(START, 10_000))

    def command(*args):
        assert cli.main(["aporte", *args, "--state", str(path), "--env", str(env)]) == 0
        return cli.load(path)

    return command


def test_writes_it_down_with_its_date_and_can_take_it_back(run):
    state = run("250,50", "Ana")
    today = datetime.now(UTC).astimezone(cli.HOME).date().isoformat()
    assert state.coming == [{"day": today, "amount": 250.5, "who": "ana"}]
    assert state.equity == 10_000
    assert "Aporte en camino:  USD 250.50 de ana" in cli.summary(state)
    assert run("cancelar").coming == []
    with pytest.raises(SystemExit, match="No hay aportes"):
        run("cancelar")


@pytest.mark.parametrize("bad", ["1.500", "0", "-5", "nan", "doscientos", "20000"])
def test_refuses_what_is_not_a_clear_amount(run, bad):
    with pytest.raises(SystemExit):
        run("--", bad, "ana") if bad.startswith("-") else run(bad, "ana")


@pytest.mark.parametrize("who", [[], ["inicio"], ["ana2"]])
def test_needs_to_know_whose_it_is(run, who):
    with pytest.raises(SystemExit, match="quién"):
        run("200", *who)


def test_each_part_is_worth_what_the_account_did_since_it_entered():
    state = engine.new_state(START, 10_000)

    def put(amount, who):
        state.coming.append({"day": "2024-10-27", "amount": amount, "who": who})

    put(1_000.0, "ana")
    put(2_000.0, "leo")
    engine.add_money(state, START)
    state.values[engine.CASH] *= 1.10
    put(1_100.0, "ana")
    engine.add_money(state, START)
    state.values[engine.CASH] *= 1.20
    parts = engine.parts(state)
    assert parts["inicio"] == (10_000, pytest.approx(13_200))
    assert parts["ana"] == (2_100, pytest.approx(1_000 * 1.32 + 1_100 * 1.20))
    assert parts["leo"] == (2_000, pytest.approx(2_640))
    assert sum(worth for _, worth in parts.values()) == pytest.approx(state.equity)
    assert "De leo: puso USD 2,000.00, hoy vale USD 2,640.00" in cli.summary(state)


def test_the_paper_account_is_compared_without_the_deposits():
    simulated, paper = engine.new_state(START, 10_000), engine.new_state(START, 10_000)
    for state in (simulated, paper):
        engine.close_day(state, START)
    simulated.coming = [{"day": "2024-10-28", "amount": 5_000.0, "who": "ana"}]
    engine.add_money(simulated, START + timedelta(days=1))
    for state in (simulated, paper):
        engine.close_day(state, START + timedelta(days=1))
    assert "simulación +0.00%" in cli.practice_summary(paper, simulated)
