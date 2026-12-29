"""The account of ``cerebro/`` trading in a made-up Alpaca paper account."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from cerebro import __main__ as cli
from cerebro import engine, practice
from cerebro.practice import BrokerError, Practice, operate, start

DAY = date(2026, 12, 23)
YESTERDAY = DAY - timedelta(days=1)
PARTS = (*engine.WEIGHTS, engine.CASH)


class FakeAlpaca:
    """Fills at ``prices``. ``refuse`` and ``lose`` make it fail on a symbol once asked."""

    def __init__(self, cash: float = 100_000.0) -> None:
        self.prices = dict.fromkeys(PARTS, 100.0)
        self.cash = cash
        self.last_equity = cash
        self.settled: float | None = None
        self.quantities: dict[str, float] = {}
        self.orders: list[dict] = []
        self.refuse: set[str] = set()
        self.lose: set[str] = set()
        self.lowest_cash = cash
        self.now = "2026-12-23T15:41:00.123456789-05:00"
        self.closes = "2026-12-23T16:00:00-05:00"
        self.open = True

    @property
    def equity(self) -> float:
        return self.cash + sum(q * self.prices.get(s, 1) for s, q in self.quantities.items())

    def send(self, method, path, body=None):  # noqa: PLR0911
        url = urlparse(path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if method == "POST":
            return self.buy_or_sell(body)
        if url.path == "/v2/clock":
            return {"is_open": self.open, "timestamp": self.now, "next_close": self.closes}
        if url.path == "/v2/calendar":
            return [{"date": str(DAY - timedelta(days=n))} for n in (5, 2, 1, 0)]
        if url.path == "/v2/account":
            settled = self.cash if self.settled is None else self.settled
            return {
                "cash": str(self.cash),
                "equity": str(self.equity),
                "last_equity": str(self.last_equity),
                "non_marginable_buying_power": str(settled),
            }
        if url.path == "/v2/positions":
            return [
                {
                    "symbol": s.replace("/", ""),
                    "qty": str(q),
                    "market_value": str(q * self.prices.get(s, 1)),
                }
                for s, q in self.quantities.items()
            ]
        if url.path == "/v2/orders:by_client_order_id":
            for order in self.orders:
                if order["client_order_id"] == query["client_order_id"]:
                    return order
            raise BrokerError("not found", 404)
        if url.path == "/v2/orders":
            return self.orders
        return next(o for o in self.orders if url.path.endswith(o["id"]))

    def buy_or_sell(self, body):
        symbol = body["symbol"]
        assert body["client_order_id"] not in {o["client_order_id"] for o in self.orders}
        assert body["time_in_force"] == ("ioc" if symbol == engine.CRYPTO else "day")
        if symbol in self.refuse:
            raise BrokerError("Alpaca respondió 403: insufficient buying power", 403)
        price = self.prices[symbol]
        size = float(body["qty"]) if "qty" in body else float(body["notional"]) / price
        sign = 1 if body["side"] == "buy" else -1
        held = self.quantities.get(symbol, 0.0) + sign * size
        assert held > -1e-6, f"sold more {symbol} than it had"
        self.quantities[symbol] = held
        if abs(held) < 1e-9:
            del self.quantities[symbol]
        self.cash -= sign * size * price
        self.lowest_cash = min(self.lowest_cash, self.cash)
        order = {
            "id": str(len(self.orders)),
            "client_order_id": body["client_order_id"],
            "symbol": symbol,
            "side": body["side"],
            "status": "filled",
            "filled_qty": str(size),
            "filled_avg_price": str(price),
        }
        self.orders.append(order)
        if symbol in self.lose:
            self.lose.discard(symbol)
            raise BrokerError("Alpaca no responde: TimeoutError")
        return order

    def sent(self) -> list[tuple[str, str]]:
        return [(o["symbol"], o["side"]) for o in self.orders]

    def weight(self, symbol: str) -> float:
        return self.quantities.get(symbol, 0.0) * self.prices[symbol] / self.equity


def history(until: date = YESTERDAY, **falling: bool) -> engine.Closes:
    """Every part rises, except the ones given, which fall."""
    size = engine.HISTORY_DAYS + 5
    first = until - timedelta(days=size - 1)
    return {
        first + timedelta(days=i): {
            s: 100 - i * 0.1 if falling.get(s) else 100 + i * 0.1 for s in PARTS
        }
        for i in range(size)
    }


@pytest.fixture
def alpaca():
    return FakeAlpaca()


@pytest.fixture
def broker(alpaca):
    return Practice(alpaca.send, sleep=lambda _: None)


def begin(broker, closes=None):
    state = start(YESTERDAY, broker.account())
    return state, operate(broker, state, closes or history(), YESTERDAY, DAY)


def test_only_knows_the_paper_address(monkeypatch):
    asked = []

    def urlopen(request, timeout):
        asked.append(request.full_url)
        raise OSError

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    with pytest.raises(BrokerError):
        practice.paper_send("k", "s")("GET", "/v2/account", None)
    assert asked == ["https://paper-api.alpaca.markets/v2/account"]


def test_the_first_day_buys_what_the_rules_ask_and_parks_the_rest(alpaca, broker):
    alpaca.prices["SPY"] = 640.0
    state, events = begin(broker)
    for symbol, weight in engine.WEIGHTS.items():
        assert alpaca.weight(symbol) == pytest.approx(weight, abs=0.006)
    assert alpaca.lowest_cash >= 0
    assert not state.rebalance_next
    assert state.last_day == DAY.isoformat()
    assert len(state.trades) == len(alpaca.orders) == 4
    assert "54% acciones" in events[0] or "53," in events[0]


def test_asks_for_the_same_as_the_simulation(alpaca, broker):
    closes = history(GLD=True)
    state, _ = begin(broker, closes)
    simulated = engine.new_state(YESTERDAY, 10_000)
    engine.advance(simulated, closes | {DAY: closes[YESTERDAY]})
    assert state.asked == simulated.asked
    for symbol, share in engine.holdings(simulated).items():
        assert alpaca.weight(symbol) == pytest.approx(share, abs=0.006)
    # Gold gets 4.5%, so there is money left for Treasury bills.
    assert alpaca.weight(engine.CASH) > 0.1


def test_nothing_to_do_sends_nothing(alpaca, broker):
    state, _ = begin(broker)
    before = len(alpaca.orders)
    after = DAY + timedelta(days=1)
    assert operate(broker, state, history(DAY), DAY, after) == []
    assert len(alpaca.orders) == before


def test_sells_before_buying_and_frees_treasury_bills(alpaca, broker):
    state, _ = begin(broker, history(SPY=True))
    assert alpaca.weight("SPY") == pytest.approx(0.135, abs=0.006)
    alpaca.last_equity, held = alpaca.equity, len(alpaca.orders)
    state.asked["reparto"]["GLD"] = 0.0  # what the monthly rule said, so gold goes down
    operate(broker, state, history(DAY), DAY, DAY + timedelta(days=1))
    sent = alpaca.sent()[held:]
    assert sent == [("GLD", "sell"), ("BIL", "sell"), ("SPY", "buy")]
    assert alpaca.lowest_cash >= 0


def test_a_lost_answer_does_not_repeat_the_order(alpaca, broker):
    alpaca.lose = {"SPY", engine.CRYPTO}
    begin(broker)
    assert len(alpaca.orders) == len(set(alpaca.sent())) == 4
    assert alpaca.weight("SPY") == pytest.approx(0.54, abs=0.006)


def test_a_run_cut_halfway_goes_on_without_repeating(alpaca, broker):
    state = start(YESTERDAY, broker.account())
    real, broken = alpaca.buy_or_sell, {"IEF"}

    def flaky(body):
        if body["symbol"] in broken:
            raise BrokerError("Alpaca no responde: TimeoutError")
        return real(body)

    alpaca.buy_or_sell = flaky
    with pytest.raises(BrokerError):
        operate(broker, state, history(), YESTERDAY, DAY)
    assert alpaca.orders
    broken.clear()
    again = start(YESTERDAY, broker.account())  # nothing had been saved
    operate(broker, again, history(), YESTERDAY, DAY)
    assert len(alpaca.sent()) == len(set(alpaca.sent()))
    for symbol, weight in engine.WEIGHTS.items():
        assert alpaca.weight(symbol) == pytest.approx(weight, abs=0.006)
    assert len(again.trades) == len(alpaca.orders)


def test_a_refused_order_is_told_and_tried_the_next_day(alpaca, broker):
    alpaca.refuse = {"GLD"}
    state, events = begin(broker)
    assert any("rechazó la orden de GLD" in e for e in events)
    assert state.rebalance_next
    alpaca.refuse = set()
    operate(broker, state, history(DAY), DAY, DAY + timedelta(days=1))
    assert alpaca.weight("GLD") == pytest.approx(0.18, abs=0.006)


def test_bitcoin_only_takes_settled_dollars(alpaca, broker):
    alpaca.settled = 3_000.0
    begin(broker)
    assert alpaca.weight(engine.CRYPTO) == pytest.approx(0.03, abs=0.001)


class SettlingAlpaca(FakeAlpaca):
    """What a fund is sold for only buys Bitcoin from the next session on."""

    def __init__(self, unsettled: float = 0.0) -> None:
        super().__init__()
        self.unsettled = unsettled

    def send(self, method, path, body=None):
        self.settled = max(0.0, self.cash - self.unsettled)
        if method == "POST" and body["symbol"] == engine.CRYPTO:
            assert float(body.get("notional", 0)) <= self.settled + 0.01
        before = self.cash
        answer = super().send(method, path, body)
        if method == "POST" and body["symbol"] != engine.CRYPTO:
            self.unsettled += max(0.0, self.cash - before)
        return answer


def test_bitcoin_waits_in_cash_until_the_dollars_settle():
    alpaca = SettlingAlpaca(unsettled=100_000)
    broker = Practice(alpaca.send, sleep=lambda _: None)
    state, events = begin(broker)
    assert engine.CRYPTO not in alpaca.quantities
    assert any("a Bitcoin le faltan USD" in e for e in events)
    assert alpaca.cash == pytest.approx(10_500, rel=0.01)
    assert state.rebalance_next

    alpaca.unsettled = 0.0
    events = operate(broker, state, history(DAY), DAY, DAY + timedelta(days=1))
    assert alpaca.weight(engine.CRYPTO) == pytest.approx(0.10, abs=0.006)
    assert not any("Bitcoin le faltan" in e for e in events)
    assert not state.rebalance_next


def test_bitcoin_paid_with_treasury_bills_takes_one_more_session():
    """It used to sell the bills, find them unsettled and buy them back, every day."""
    alpaca = SettlingAlpaca()
    broker = Practice(alpaca.send, sleep=lambda _: None)
    state, _ = begin(broker, history(SPY=True))
    alpaca.quantities[engine.CASH] += alpaca.quantities.pop(engine.CRYPTO)
    for n in (1, 2):
        alpaca.unsettled = 0.0
        last, today = DAY + timedelta(days=n - 1), DAY + timedelta(days=n)
        operate(broker, state, history(last, SPY=True), last, today)
    assert alpaca.weight(engine.CRYPTO) == pytest.approx(0.10, abs=0.006)
    assert alpaca.lowest_cash >= 0


def test_a_refused_bitcoin_order_also_keeps_its_dollars(alpaca, broker):
    alpaca.refuse = {engine.CRYPTO}
    _, events = begin(broker)
    assert any("rechazó la orden de BTC/USD" in e for e in events)
    assert alpaca.cash == pytest.approx(10_500, rel=0.01)


def test_a_fall_past_the_limit_sells_everything_and_stays_out(alpaca, broker):
    state, _ = begin(broker)
    alpaca.prices |= dict.fromkeys(engine.WEIGHTS, 65.0)
    alpaca.last_equity = alpaca.equity
    events = operate(broker, state, history(DAY), DAY, DAY + timedelta(days=1))
    assert any("FRENO" in e for e in events)
    assert set(alpaca.quantities) == {engine.CASH}
    count = len(alpaca.orders)
    later = DAY + timedelta(days=2)
    assert (
        operate(broker, state, history(DAY + timedelta(days=1)), DAY + timedelta(days=1), later)
        == []
    )
    assert len(alpaca.orders) == count


def test_the_month_changes_even_if_its_first_day_failed(alpaca, broker):
    state, _ = begin(broker)
    state.asked["reparto"] = dict.fromkeys(engine.WEIGHTS, 0.0)
    later = date(2027, 1, 6)
    operate(broker, state, history(later - timedelta(days=1)), later - timedelta(days=1), later)
    assert state.asked["reparto"]["SPY"] == 0.54


def test_leaves_an_account_with_something_else_alone(alpaca, broker):
    alpaca.quantities["AAPL"] = 1.0
    with pytest.raises(BrokerError, match="AAPL"):
        broker.account()
    assert not alpaca.orders


def test_does_not_trade_with_old_prices(alpaca, broker):
    state = start(YESTERDAY, broker.account())
    with pytest.raises(engine.PriceError):
        operate(broker, state, history(YESTERDAY - timedelta(days=1)), YESTERDAY, DAY)
    assert not alpaca.orders


@pytest.mark.parametrize(
    ("clock", "is_open", "expected"),
    [
        ("15:39:00-05:00", True, None),
        ("15:40:01-05:00", True, DAY),
        ("15:50:01-05:00", True, DAY),
        ("15:58:00-05:00", True, None),
        ("15:50:01-05:00", False, None),
    ],
)
def test_trades_only_near_the_close(alpaca, broker, clock, is_open, expected):
    alpaca.now, alpaca.open = f"2026-12-23T{clock}", is_open
    assert broker.session_to_trade() == expected


def test_follows_the_clock_on_short_days(alpaca, broker):
    alpaca.now, alpaca.closes = "2026-12-24T12:50:00-05:00", "2026-12-24T13:00:00-05:00"
    assert broker.session_to_trade() == date(2026, 12, 24)


def test_previous_session_skips_closed_days(broker):
    assert broker.previous_session(DAY) == YESTERDAY


# --- The command ---------------------------------------------------------------


@pytest.fixture
def command(alpaca, tmp_path, monkeypatch):
    monkeypatch.setattr(practice, "paper_send", lambda *_: alpaca.send)
    monkeypatch.setattr(cli, "daily_closes", lambda *_: history())
    monkeypatch.setattr(cli, "notify", lambda *_: None)
    env = tmp_path / ".env"
    env.write_text("ALPACA_API_KEY=k\nALPACA_API_SECRET=s\nALPACA_PAPER=true\n")

    def run(name):
        return cli.main([name, "--state", str(tmp_path / "estado.json"), "--env", str(env)])

    return run, env, tmp_path


def test_trades_once_a_day_and_shows_it(command, alpaca, capsys):
    run, _, folder = command
    simulated = engine.new_state(YESTERDAY, 10_000)
    cli.save(folder / "estado.json", simulated)
    assert run("practica") == 0
    assert not alpaca.orders
    assert run("operar") == run("operar") == 0
    assert len(alpaca.orders) == 4
    assert datetime.fromisoformat(cli.load(folder / "practica.json").last_day).date() == DAY
    run("estado")
    assert "Cuenta de práctica de Alpaca" in capsys.readouterr().out


def test_refuses_settings_that_are_not_for_practice(command, alpaca):
    run, env, folder = command
    env.write_text("ALPACA_API_KEY=k\nALPACA_API_SECRET=s\nALPACA_PAPER=false\n")
    assert run("practica") == run("operar") == 1
    assert not alpaca.orders
    assert not (folder / "practica.json").exists()


def test_rearm_reaches_the_paper_account(command):
    run, _, folder = command
    cli.save(folder / "estado.json", engine.new_state(YESTERDAY, 10_000))
    braked = engine.new_state(YESTERDAY, 100_000)
    braked.braked = True
    cli.save(folder / "practica.json", braked)
    assert run("rearmar") == 0
    assert not cli.load(folder / "practica.json").braked
