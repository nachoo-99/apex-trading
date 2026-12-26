"""The trades a model proposes: what is allowed, what they do and how they are judged."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from cerebro import __main__ as cli
from cerebro import bets, engine, trader
from cerebro.engine import CASH
from cerebro.model import PlanError

DAY = date(2026, 12, 23)
NEXT = DAY + timedelta(days=1)
NIGHT = datetime(2026, 12, 23, 22, 45, tzinfo=UTC)


def state_with_trader(cash: float = 10_000.0) -> engine.State:
    state = engine.new_state(DAY, cash)
    state.trader = bets.new_trader(state)
    return state


def order(**changes) -> dict:
    return {
        "symbol": "QQQ",
        "reason": "porque sí",
        "wrong_if": "baja",
        "stop": 95.0,
        "target": 110.0,
        "max_sessions": 5,
        "last": 100.0,
        "from": NEXT.isoformat(),
    } | changes


def play(state, *days, symbol="QQQ", first=(100.0, 100.0, 100.0, 100.0)) -> list[str]:
    """Each day is (open, high, low, close), from the day after ``DAY``."""
    prices = {DAY + timedelta(days=i): bar for i, bar in enumerate([first, *days])}
    events = []
    for day in sorted(prices)[1:]:
        events += bets.session(state, day - timedelta(days=1), day, {symbol: prices})
    return events


# --- A trade, from start to end ---------------------------------------------------


def test_enters_at_the_opening_and_leaves_at_the_target():
    state = state_with_trader()
    state.trader["orders"] = [order()]
    events = play(state, (100, 104, 99, 103), (104, 112, 103, 111))
    (done,) = state.trader["closed"]
    assert done["entry"] == 100
    assert done["price"] == 110
    assert done["paid"] == pytest.approx(250)  # 2.5% of the account
    assert done["dollars"] == pytest.approx(250 * (0.999 * 1.10 * 0.999 - 1))
    assert state.equity == pytest.approx(10_000 + done["dollars"])
    assert "porque sí" in events[0]
    assert "objetivo" in events[1]


def test_a_day_that_touches_both_exits_counts_as_the_losing_one():
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, (100, 115, 90, 112))
    (done,) = state.trader["closed"]
    assert done["price"] == 95
    assert done["dollars"] < 0


def test_a_gap_under_the_stop_sells_at_the_opening():
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, (100, 101, 99, 100), (80, 85, 79, 84))
    assert state.trader["closed"][0]["price"] == 80


def test_leaves_when_the_time_is_over():
    state = state_with_trader()
    state.trader["orders"] = [order(max_sessions=2)]
    play(state, (100, 101, 99, 100), (100, 102, 99, 101), (101, 120, 100, 119))
    (done,) = state.trader["closed"]
    assert (done["price"], done["sessions"]) == (101, 2)


@pytest.mark.parametrize("opening", [94.0, 97.5, 104.0, 111.0])
def test_does_not_enter_if_the_opening_breaks_the_plan(opening):
    state = state_with_trader()
    state.trader["orders"] = [order()]
    events = play(state, (opening, opening, opening, opening))
    allowed = bets.problem(order(), opening) is None
    assert bool(state.trader["open"]) == allowed
    assert not state.trader["orders"]
    assert events
    assert not allowed or opening == 97.5


def test_waits_for_the_first_opening_after_it_was_written():
    state = state_with_trader()
    state.trader["orders"] = [order(**{"from": (NEXT + timedelta(days=1)).isoformat()})]
    play(state, (100, 101, 99, 100))
    assert state.trader["orders"]
    assert not state.trader["open"]


def test_a_split_does_not_look_like_a_loss():
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, (100, 101, 99, 100))
    before = state.equity
    after = {NEXT: (10, 10.1, 9.9, 10), NEXT + timedelta(days=1): (10, 10.2, 9.8, 10)}
    bets.session(state, NEXT, NEXT + timedelta(days=1), {"QQQ": after})
    assert state.equity == pytest.approx(before)
    assert state.trader["open"][0]["stop"] == pytest.approx(9.5)


def test_an_impossible_price_changes_nothing():
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, (100, 101, 99, 100))
    saved = json.dumps(state.to_dict())
    bars = {"QQQ": {NEXT: (100, 101, 99, 100), NEXT + timedelta(days=1): (10, 10, 10, 10)}}
    with pytest.raises(engine.PriceError):
        bets.session(state, NEXT, NEXT + timedelta(days=1), bars)
    assert json.dumps(state.to_dict()) == saved


def test_a_halted_share_keeps_its_value():
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, (100, 101, 99, 100))
    before = state.equity
    bets.session(state, NEXT, NEXT + timedelta(days=1), {"QQQ": {NEXT: (100, 101, 99, 100)}})
    assert state.equity == before


# --- Limits of the whole account --------------------------------------------------


def test_never_more_than_four_nor_more_than_a_tenth():
    state = state_with_trader()
    names = list(trader.UNIVERSE)[:6]
    state.trader["orders"] = [order(symbol=s) for s in names]
    flat = {DAY: (100, 100, 100, 100), NEXT: (100, 101, 99, 100)}
    bets.session(state, DAY, NEXT, dict.fromkeys(names, flat))
    assert len(state.trader["open"]) == 4
    assert state.in_trades <= 0.10 * 10_000


def test_the_insurance_shrinks_new_trades():
    state = state_with_trader()
    state.peak = state.equity / 0.80  # 20% under its peak
    state.trader["orders"] = [order()]
    play(state, (100, 101, 99, 100))
    paid = state.trader["open"][0]["paid"]
    assert paid == pytest.approx(250 * engine.insurance(0.20))
    assert paid < 250


def test_the_brake_closes_the_trades():
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, (100, 101, 99, 100))
    state.braked = True
    state.trader["orders"] = [order(symbol="XLE")]
    later = {NEXT: (100, 101, 99, 100), NEXT + timedelta(days=1): (99, 100, 98, 99)}
    bets.session(state, NEXT, NEXT + timedelta(days=1), {"QQQ": later, "XLE": later})
    assert not state.trader["open"]
    assert not state.trader["orders"]


def test_turns_itself_off_after_losing_two_percent_of_the_account():
    state = state_with_trader()
    state.trader["closed"] = [{"dollars": -199.0}]
    state.trader["orders"] = [order()]
    events = play(state, (100, 101, 90, 91))
    assert state.trader["stopped"]
    assert any("se apaga" in e for e in events)
    assert state.reserved == 0


def test_the_rules_leave_room_only_while_it_is_on():
    size = engine.HISTORY_DAYS
    closes = {
        DAY - timedelta(days=size - 1 - i): dict.fromkeys((*engine.WEIGHTS, CASH), 100 + i * 0.1)
        for i in range(size)
    }
    state = engine.new_state(DAY, 10_000)
    plain = engine.decide(state, closes, DAY, True, {})[1]
    state.trader = bets.new_trader(state)
    with_model = engine.decide(state, closes, DAY, True, {})[1]
    assert sum(plain.values()) == pytest.approx(1)
    assert sum(with_model.values()) == pytest.approx(0.9)


def test_the_account_and_the_trades_move_together():
    size = engine.HISTORY_DAYS
    closes = {
        DAY - timedelta(days=size - 1 - i): dict.fromkeys((*engine.WEIGHTS, CASH), 100.0)
        for i in range(size)
    }
    closes[NEXT] = dict(closes[DAY])
    state = state_with_trader()
    state.trader["orders"] = [order()]
    raw = {"o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1.0}
    engine.advance(state, closes, trades=trader.trades_with({"QQQ": {DAY: raw, NEXT: raw}}))
    assert state.in_trades == pytest.approx(250 * 0.999)
    assert state.days[-1]["equity"] == pytest.approx(state.equity, abs=0.01)
    again = engine.State.from_dict(json.loads(json.dumps(state.to_dict())))
    assert again.equity == pytest.approx(state.equity)


# --- The verdict --------------------------------------------------------------


def closed_trades(count: int, gain: float, listed: float = 0.0) -> list[dict]:
    return [
        {
            "gain": gain + (0.01 if i % 2 else -0.01),
            "list": listed,
            "dollars": gain * 250,
            "spent": 5,
        }
        for i in range(count)
    ]


@pytest.mark.parametrize(
    ("count", "gain", "listed", "expected"),
    [
        (99, 0.05, 0.0, "todavía no"),
        (100, 0.01, 0.0, "SIRVE"),
        (100, 0.01, 0.01, "NO SIRVE"),  # went up as much as the whole list
        (100, 0.0001, 0.0, "NO SIRVE"),
    ],
)
def test_is_judged_once_against_the_list(count, gain, listed, expected):
    account = {"closed": closed_trades(count, gain, listed)}
    assert bets.verdict(account).startswith(expected) or expected in bets.verdict(account)[:80]
    if count == 100:
        account["closed"] += closed_trades(50, -0.5)
        assert bets.verdict(account).startswith(expected)


# --- What the model sees and may answer ------------------------------------------


def market(until: date = DAY, size: int = 260) -> dict:
    days = {
        until - timedelta(days=size - 1 - i): {
            "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1000.0,
        }
        for i in range(size)
    }  # fmt: skip
    return {s: dict(days) for s in trader.UNIVERSE}


def proposal(**changes) -> dict:
    return {
        "simbolo": "QQQ", "motivo": "m", "se_equivoca_si": "x",
        "stop": 95.0, "objetivo": 110.0, "ruedas": 5,
    } | changes  # fmt: skip


@pytest.mark.parametrize(
    "bad",
    [
        {"simbolo": "GME"},
        {"stop": 80.0},
        {"stop": 99.5},
        {"stop": 101.0},
        {"stop": -5.0},
        {"objetivo": 102.0},
        {"ruedas": 60},
        {"motivo": " "},
    ],
)
def test_leaves_out_what_breaks_the_limits(bad):
    account = state_with_trader().trader
    answer = {"trades": [proposal(**bad), proposal(simbolo="XLE")]}
    orders, refused = trader.check(answer, account, market(), DAY, 4)
    assert [o["symbol"] for o in orders] == ["XLE"]
    assert len(refused) == 1


def test_no_repeats_and_two_a_day_at_most():
    account = state_with_trader().trader
    account["open"] = [{"symbol": "SMH"}]
    names = ["SMH", "QQQ", "QQQ", "XLE", "XLF"]
    answer = {"trades": [proposal(simbolo=s) for s in names]}
    orders, refused = trader.check(answer, account, market(), DAY, 3)
    assert [o["symbol"] for o in orders] == ["QQQ", "XLE"]
    assert len(refused) == 3


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        (NIGHT, NEXT),
        (datetime(2026, 12, 24, 11, 45, tzinfo=UTC), NEXT),  # before the opening
        (datetime(2026, 12, 24, 14, 31, tzinfo=UTC), NEXT + timedelta(days=1)),
    ],
)
def test_never_enters_at_an_opening_it_could_have_seen(written, expected):
    assert trader.first_day(written) == expected


def test_the_prompt_has_the_whole_list_and_no_later_prices():
    prompt = trader.build_prompt(state_with_trader().trader, market(), DAY, 4)
    data = json.loads(prompt.split("\n\n", 1)[1])
    assert set(data["mercado"]) == set(trader.UNIVERSE)
    assert data["mercado"]["QQQ"]["dias_apertura_max_min_cierre_volumen"][-1][0] == "12-23"
    assert len(prompt) < 120_000


# --- The daily question ------------------------------------------------------------


class Client:
    def __init__(self, answer, stop_reason="end_turn"):
        self.asked = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))
        self.answer, self.stop_reason = answer, stop_reason

    def create(self, **request):
        self.asked.append(request)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(self.answer))],
            stop_reason=self.stop_reason,
            model="claude-opus-5-6",
            usage=SimpleNamespace(input_tokens=30_000, output_tokens=4_000),
        )


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setattr(trader, "daily_bars", lambda *_: market())

    def run(state, client, now=NIGHT):
        return trader.think(state, client, now, None, lambda: None)

    return run


def test_asks_once_per_close_and_writes_the_plan_down(ask):
    state, client = state_with_trader(), Client({"lectura": "l", "trades": [proposal()]})
    events = ask(state, client)
    assert "QQQ" in events[1]
    assert ask(state, client) == []
    assert len(client.asked) == 1
    (written,) = state.trader["orders"]
    assert written["from"] == NEXT.isoformat()
    assert state.trader["spent"]["2026-12"] == pytest.approx(0.20)
    assert "Compra a la próxima apertura: QQQ" in trader.summary(state.trader)


def test_doing_nothing_is_an_answer(ask):
    state = state_with_trader()
    assert ask(state, Client({"lectura": "nada claro", "trades": []})) == []
    assert "nada claro" in trader.summary(state.trader)


def test_a_rejected_answer_is_paid_and_asked_again_later(ask):
    state = state_with_trader()
    with pytest.raises(PlanError):
        ask(state, Client({}, stop_reason="schema_enforcement_failed"))
    assert state.trader["spent"]["2026-12"] > 0
    assert state.trader["decided"] is None
    assert not state.trader["orders"]


@pytest.mark.parametrize("reason", ["full", "stopped", "braked"])
def test_does_not_pay_for_an_answer_it_cannot_use(ask, reason):
    state, client = state_with_trader(), Client({})
    if reason == "full":
        state.trader["open"] = [{"value": 1.0}] * 4
    elif reason == "stopped":
        state.trader["stopped"] = "x"
    else:
        state.braked = True
    assert ask(state, client) == []
    assert not client.asked


def test_stops_asking_at_the_monthly_limit(ask):
    state, client = state_with_trader(), Client({})
    state.trader["spent"]["2026-12"] = trader.MONTHLY_LIMIT
    with pytest.raises(PlanError, match="gastaron"):
        ask(state, client)
    assert not client.asked


def test_does_not_decide_with_an_account_that_is_behind(ask):
    state = state_with_trader()
    state.last_day = (DAY - timedelta(days=1)).isoformat()
    with pytest.raises(PlanError, match="precios"):
        ask(state, Client({}))


def test_turning_it_on_and_off(tmp_path):
    path, env = tmp_path / "estado.json", tmp_path / ".env"
    env.write_text("")
    cli.save(path, engine.new_state(DAY, 10_000))

    def run(command):
        return trader.main([command, "--state", str(path), "--env", str(env)])

    assert run("pensar") == 0  # it was never turned on
    run("prender")
    assert cli.load(path).reserved == 0.10
    run("apagar")
    assert cli.load(path).reserved == 0
    run("prender")
    assert cli.load(path).reserved == 0.10
    state = cli.load(path)
    state.trader["stopped"] = "perdió 2% de la cuenta"
    cli.save(path, state)
    with pytest.raises(SystemExit):
        run("prender")
