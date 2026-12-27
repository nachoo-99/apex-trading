"""The trades a model proposes: what is allowed, what they do and how they are judged."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from cerebro import __main__ as cli
from cerebro import bets, engine, playbook, rule, trader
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


def test_a_trend_trade_lets_the_gain_run_and_leaves_when_it_turns():
    state = state_with_trader()
    state.trader["orders"] = [order(target=None, trail=0.10, max_sessions=60)]
    play(
        state,
        (100, 112, 99, 110),  # a fixed target would have sold here
        (110, 131, 109, 130),
        (130, 151, 129, 150),
        (149, 149, 130, 132),  # 10% under the highest close: 135
    )
    (done,) = state.trader["closed"]
    assert done["price"] == pytest.approx(135)
    assert "había subido" in done["why"]
    assert done["first_stop"] == 95


def test_the_exit_never_goes_down_nor_uses_the_same_day():
    state = state_with_trader()
    state.trader["orders"] = [order(target=None, trail=0.10, max_sessions=60)]
    play(state, (100, 101, 96, 97))
    assert state.trader["open"][0]["stop"] == 95
    bars = {NEXT: (100, 101, 96, 97), NEXT + timedelta(days=1): (97, 125, 96, 120)}
    bets.session(state, NEXT, NEXT + timedelta(days=1), {"QQQ": bars})
    assert state.trader["open"][0]["stop"] == pytest.approx(108)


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
            "rules": bets.VERSION,
            "strategy": "lider",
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
    """Everything goes up 0.1% a day until 100, and moves 2% within the day."""
    days = {}
    for i in range(size):
        price = 100 * 1.001 ** (i - size + 1)
        days[until - timedelta(days=size - 1 - i)] = {
            "o": price, "h": price * 1.01, "l": price * 0.99, "c": price, "v": 1000.0,
        }  # fmt: skip
    return {s: dict(days) for s in (*trader.UNIVERSE, *trader.REFERENCES)}


def falling(names) -> dict:
    """The same list, with ``names`` 30% down in the last ten days."""
    bars = market()
    for symbol in names:
        for i, day in enumerate(sorted(bars[symbol])[-10:]):
            bar = bars[symbol][day]
            bars[symbol][day] = {k: v * (1 - 0.03 * (i + 1)) for k, v in bar.items()}
    return bars


def proposal(**changes) -> dict:
    return {
        "simbolo": "QQQ", "estrategia": "lider", "motivo": "m", "se_equivoca_si": "x",
        "stop": 95.0, "objetivo": None, "ruedas": None,
    } | changes  # fmt: skip


@pytest.mark.parametrize(
    "bad",
    [
        {"simbolo": "GME"},
        {"stop": 80.0},
        {"stop": 99.5},
        {"stop": 101.0},
        {"stop": -5.0},
        {"simbolo": "LLY"},  # not a leader
        {"estrategia": "ruptura"},  # normal volume
        {"estrategia": "refugio"},  # the market is fine
        {"estrategia": "inventada"},
        {"motivo": " "},
    ],
)
def test_leaves_out_what_breaks_the_limits(bad):
    account = state_with_trader().trader
    answer = {"trades": [proposal(**bad), proposal(simbolo="XLE")]}
    orders, refused = trader.check(answer, account, market(), DAY, 4)
    assert [o["symbol"] for o in orders] == ["XLE"]
    assert len(refused) == 1


def test_a_trend_order_has_its_exit_written_by_the_code():
    account = state_with_trader().trader
    answer = {"trades": [proposal(objetivo=101.0, ruedas=1), proposal(simbolo="XLE", stop=90.0)]}
    first, second = trader.check(answer, account, market(), DAY, 4)[0]
    assert (first["target"], first["max_sessions"]) == (None, playbook.TREND_SESSIONS)
    assert first["trail"] == pytest.approx(0.06, abs=0.001)  # three daily ranges of 2%
    assert second["trail"] == pytest.approx(0.10)  # its first stop is further
    assert "la salida sube detrás" in bets.exit_plan(first)


@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        ({"objetivo": 110.0, "ruedas": 5}, True),
        ({"objetivo": 104.0, "ruedas": 5}, False),
        ({"objetivo": 110.0, "ruedas": 20}, False),
        ({"objetivo": 110.0}, False),
        ({"ruedas": 5}, False),
    ],
)
def test_a_bounce_needs_its_own_target_and_time(changes, accepted):
    given = proposal(estrategia="rebote") | changes
    measured = {"rsi": 30, "over_200": 0.1, "range": 0.02}
    written = {
        "strategy": "rebote", "stop": 95.0, "last": 100.0,
        "target": given["objetivo"], "max_sessions": given["ruedas"],
    }  # fmt: skip
    said = playbook.objection(written, measured, playbook.GOOD, set())
    assert (said is None) == accepted


def test_the_state_of_the_market():
    names = list(trader.UNIVERSE)

    def state(down):
        return playbook.market(playbook.measures(falling(down), names))

    assert state([]) == playbook.GOOD
    assert state(["SPY"]) == playbook.MIXED
    assert state(names) == playbook.MIXED
    assert state(["SPY", *names]) == playbook.BAD


def losing(count: int, strategy: str = "lider") -> list[dict]:
    return [t | {"strategy": strategy} for t in closed_trades(count, -0.02)]


def test_a_strategy_that_loses_to_the_list_is_paused_for_good():
    account = state_with_trader().trader
    account["closed"] = losing(playbook.PAUSE_AFTER - 1)
    assert not playbook.paused(account)
    account["closed"] = losing(playbook.PAUSE_AFTER)
    assert playbook.paused(account) == {"lider"}
    orders, refused = trader.check({"trades": [proposal()]}, account, market(), DAY, 4)
    assert not orders
    assert "pausa" in refused[0]
    account["closed"] += closed_trades(5, 0.9)
    assert playbook.paused(account) == {"lider"}


def test_trades_from_before_the_strategies_do_not_count():
    account = state_with_trader().trader
    account["closed"] = [{k: v for k, v in t.items() if k != "rules"} for t in losing(100)]
    assert "Van 0 de 100" in bets.verdict(account)
    assert not playbook.paused(account)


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
    assert set(data["lista"]) == set(trader.UNIVERSE)
    assert set(data["panorama"]["referencias"]) == set(trader.REFERENCES)
    assert data["panorama"]["estado"] == playbook.GOOD
    assert data["lista"]["QQQ"]["dias_apertura_max_min_cierre_volumen"][-1][0] == "12-23"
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
    state, client = (
        state_with_trader(),
        Client({"mercado": "m", "lectura": "l", "trades": [proposal()]}),
    )
    events = ask(state, client)
    assert "QQQ" in events[1]
    assert ask(state, client) == []
    assert len(client.asked) == 1
    (written,) = state.trader["orders"]
    assert written["from"] == NEXT.isoformat()
    assert state.trader["spent"]["2026-12"] == pytest.approx(0.20)
    summary = trader.summary(state.trader)
    assert "Compra a la próxima apertura: QQQ" in summary
    assert bets.exit_plan(written) in summary


def test_doing_nothing_is_an_answer(ask):
    state = state_with_trader()
    assert ask(state, Client({"mercado": "m", "lectura": "nada claro", "trades": []})) == []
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


def closed_one(state) -> dict:
    account = state.trader
    account["orders"] = trader.check({"trades": [proposal()]}, account, market(), DAY, 4)[0]
    account["orders"][0]["from"] = NEXT.isoformat()
    play(state, (100, 101, 94, 95))
    return account["closed"][0]


def test_reviews_each_closed_trade_once_and_keeps_it_from_the_model(ask):
    state = state_with_trader()
    trade = closed_one(state)
    lesson = {"numero": 0, "causa": trader.CAUSES[2], "leccion": "entró tarde"}
    client = Client({"revisiones": [lesson]})
    events = trader.review(state, client, NIGHT, None, lambda: None)
    assert "entró tarde" in events[0]
    assert trader.review(state, client, NIGHT, None, lambda: None) == []
    assert len(client.asked) == 1
    assert trade["lesson"] == "entró tarde"
    assert "entró tarde" in trader.lessons(state.trader)
    assert "Estrategia lider: 0 ganados de 1" in trader.summary(state.trader)
    prompt = trader.build_prompt(state.trader, market(), DAY, 4)
    assert "entró tarde" not in prompt
    assert json.loads(prompt.split("\n\n", 1)[1])["resultados"]["lider"]["cerrados"] == 1


def test_a_review_that_fails_is_tried_again(ask):
    state = state_with_trader()
    trade = closed_one(state)
    with pytest.raises(PlanError):
        trader.review(state, Client({}, "refusal"), NIGHT, None, lambda: None)
    assert "lesson" not in trade
    assert state.trader["spent"]["2026-12"] > 0


def test_the_account_of_before_still_works(ask):
    """The one already running has a trade without strategy, trail nor first stop."""
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, (100, 101, 99, 100))
    del state.trader["open"][0]["first_stop"], state.trader["open"][0]["top"]
    assert "Sale en 95.00" in trader.summary(state.trader)
    ask(state, Client({"mercado": "m", "lectura": "l", "trades": []}))
    later = {NEXT: (100, 101, 99, 100), NEXT + timedelta(days=1): (99, 100, 90, 91)}
    bets.session(state, NEXT, NEXT + timedelta(days=1), {"QQQ": later})
    assert trader.review(state, Client({}), NIGHT, None, lambda: None) == []
    assert "QQQ, 2026-12-24" in trader.summary(state.trader)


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


# --- Against its own manual, without a model ----------------------------------------


def after(bars: dict, moves: list[float]) -> dict:
    """The same prices and then these closes, against the last one."""
    for days in bars.values():
        last = days[DAY]["c"]
        for i, move in enumerate(moves):
            price = last * (1 + move)
            days[NEXT + timedelta(days=i)] = {
                "o": price, "h": price, "l": price, "c": price, "v": 1000.0,
            }  # fmt: skip
    return bars


@pytest.mark.parametrize(
    "days",
    [
        [(100, 104, 99, 103), (104, 112, 103, 111)],  # target
        [(100, 101, 94, 96)],  # stop on the first day
        [(100, 101, 99, 100), (80, 85, 79, 84)],  # gap
        [(100, 101, 99, 100)] * 5,  # time
    ],
)
def test_a_signal_ends_like_the_same_trade_of_the_account(days):
    state = state_with_trader()
    state.trader["orders"] = [order()]
    play(state, *days)
    (done,) = state.trader["closed"]
    prices = {DAY + timedelta(days=i): b for i, b in enumerate([(100, 100, 100, 100), *days])}
    ended, extra = rule.follow(order(), "QQQ", {"QQQ": prices}, DAY)
    assert ended
    assert extra == pytest.approx(done["gain"] - done["list"])


def test_waits_for_every_signal_and_then_writes_it_once(monkeypatch):
    state = state_with_trader()
    trade = closed_one(state)
    bars = after(market(), [0.0, 0.01])
    monkeypatch.setattr(rule, "daily_bars", lambda *_: bars)
    state.last_day = (NEXT + timedelta(days=1)).isoformat()
    rule.compare(state, NIGHT, None)
    assert "rule" not in trade
    assert rule.summary(state.trader) == ""

    after(bars, [0.0, 0.01, -0.5])  # now all of them hit their stop
    rule.compare(state, NIGHT, None)
    assert "rule" not in trade  # the account hasn't seen that day yet
    state.last_day = (NEXT + timedelta(days=2)).isoformat()
    rule.compare(state, NIGHT, None)
    assert trade["rule"]["count"] == playbook.LEADERS
    assert trade["rule"]["extra"] == pytest.approx(0.5 * 0.999 * 0.998 - 0.5)
    assert "en 1 (t" in rule.summary(state.trader)

    monkeypatch.setattr(rule, "daily_bars", lambda *_: pytest.fail("asked again"))
    rule.compare(state, NIGHT, None)


def test_what_it_already_had_that_night_was_not_an_option():
    state = state_with_trader()
    trade = closed_one(state)
    bars = after(market(), [0.0, -0.5])
    other = {"symbol": "XLE", "day": (DAY - timedelta(days=3)).isoformat()}
    state.trader["open"] = [other]
    assert rule.by_rule(state.trader, trade, bars)["count"] == playbook.LEADERS - 1


def test_a_signal_that_opens_outside_its_plan_does_not_count():
    prices = {"QQQ": {DAY: (100,) * 4, NEXT: (94,) * 4}}
    assert rule.follow(order(), "QQQ", prices, DAY) == (True, None)


def test_the_fixed_exits_are_the_ones_of_the_manual():
    measured = {"range": 0.02}
    trend = rule.fixed_exit("lider", measured, 100.0)
    assert (trend["stop"], trend["trail"]) == (pytest.approx(94), pytest.approx(0.06))
    assert (trend["target"], trend["max_sessions"]) == (None, playbook.TREND_SESSIONS)
    refuge = rule.fixed_exit("refugio", measured, 100.0)
    assert (refuge["stop"], refuge["target"]) == (pytest.approx(96), pytest.approx(106))
    assert (refuge["trail"], refuge["max_sessions"]) == (None, 20)


def test_the_model_never_reads_it():
    state = state_with_trader()
    trade = closed_one(state)
    before = trader.build_prompt(state.trader, market(), DAY, 4)
    trade["rule"] = {"count": 7, "extra": 0.1234}
    assert trader.build_prompt(state.trader, market(), DAY, 4) == before
    assert json.dumps(state.to_dict())
    assert bets.VERSION == 2  # adding this doesn't start the 100 again


def test_one_failing_does_not_stop_the_other(monkeypatch, capsys):
    state, saved = state_with_trader(), []
    monkeypatch.setattr(trader, "review", lambda *_: 1 / 0)
    monkeypatch.setattr(rule, "compare", lambda *_: saved.append("compared"))
    assert trader.look_back(state, None, None, lambda: saved.append("saved")) == []
    assert saved == ["compared", "saved"]
    assert "ZeroDivisionError" in capsys.readouterr().err
