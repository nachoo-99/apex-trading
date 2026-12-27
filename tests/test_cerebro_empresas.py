"""The companies kept for years: the reports, the rule, the money and the choice."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from cerebro import __main__ as cli
from cerebro import balances, chooser, companies, engine, trader
from cerebro.engine import CASH, STOCKS
from cerebro.model import PlanError

DAY = date(2026, 12, 23)
NIGHT = datetime(2026, 12, 23, 22, 55, tzinfo=UTC)
NAMES = [f"C{i}" for i in range(8)]


# --- What a company reports ---------------------------------------------------------


def row(start, end, val, form="10-Q", filed=None) -> dict:
    return {"end": end, "val": val, "form": form, "filed": filed or end} | (
        {"start": start} if start else {}
    )


def flow(scale: float = 1.0) -> list[dict]:
    """Four full years, and nine months of the fifth with the same ones of before."""
    years = [
        row(f"{y}-01-01", f"{y}-12-31", v * scale, "10-K")
        for y, v in zip(range(2022, 2026), (100, 110, 121, 133), strict=True)
    ]
    return [
        *years,
        row("2024-01-01", "2024-09-30", 90 * scale),
        row("2025-01-01", "2025-09-30", 100 * scale),
        row("2026-07-01", "2026-09-30", 40 * scale),
        row("2026-01-01", "2026-09-30", 115 * scale),
    ]


def filing(**changes) -> dict:
    end = "2026-09-30"
    tags = {
        "Revenues": {"USD": flow()},
        "NetIncomeLoss": {"USD": flow(0.2)},
        "NetCashProvidedByUsedInOperatingActivities": {"USD": flow(0.3)},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"USD": flow(0.05)},
        "Assets": {"USD": [row(None, end, 200.0)]},
        "StockholdersEquity": {"USD": [row(None, end, 150.0)]},
        "LongTermDebt": {"USD": [row(None, end, 30.0)]},
        "WeightedAverageNumberOfDilutedSharesOutstanding": {
            "shares": [row("2026-07-01", end, 10.0), row("2026-01-01", end, 11.0)]
        },
    } | changes
    return {"facts": {"us-gaap": {t: {"units": u} for t, u in tags.items() if u}}}


def test_the_last_twelve_months_join_the_year_and_the_quarters():
    report = balances.report(filing(), DAY)
    assert report.revenue == pytest.approx(133 + 115 - 100)
    assert report.revenue_before == pytest.approx(121 + 100 - 90)
    assert report.free_cash == pytest.approx(148 * 0.25)
    assert report.yearly_revenue == [100, 110, 121, 133]
    assert (report.debt, report.shares) == (30, 10)
    assert companies.good(report)


def test_a_restated_figure_wins():
    rows = [*flow(), row("2025-01-01", "2025-12-31", 140, "10-K/A", "2026-12-01")]
    assert balances.report(filing(Revenues={"USD": rows}), DAY).yearly_revenue[-1] == 140


def test_a_company_that_changed_the_name_of_a_figure():
    new = "RevenueFromContractWithCustomerExcludingAssessedTax"
    old, recent = flow()[:3], flow()[1:]
    joined = balances.report(filing(Revenues={"USD": old}, **{new: {"USD": recent}}), DAY)
    assert joined.yearly_revenue == [100, 110, 121, 133]
    other = [r | {"val": r["val"] * 2} for r in old]
    assert balances.report(filing(Revenues={"USD": other}, **{new: {"USD": recent}}), DAY) is None


@pytest.mark.parametrize("missing", ["Revenues", "Assets", "NetIncomeLoss"])
def test_a_gap_is_never_guessed(missing):
    assert balances.report(filing(**{missing: None}), DAY) is None


def test_old_reports_are_not_used():
    assert balances.report(filing(), date(2027, 6, 1)) is None


def test_without_its_debt_everything_it_owes_counts():
    assert balances.report(filing(LongTermDebt=None), DAY).debt == 50


@pytest.mark.parametrize(
    "bad",
    [
        {"revenue": 100.0},  # sells less than a year ago
        {"profit": 5.0},
        {"free_cash": -1.0},
        {"debt": 900.0},
        {"yearly_revenue": [100.0, 101.0, 102.0, 103.0]},
        {"yearly_profit": [10.0, 10.0, -1.0, 20.0]},
    ],
)
def test_the_rule_leaves_out(bad):
    report = balances.report(filing(), DAY)
    for name, value in bad.items():
        setattr(report, name, value)
    assert not companies.good(report)


def candidate(symbol: str, **changes) -> dict:
    return {
        "symbol": symbol, "cik": int(symbol[1:]) + 1, "name": f"Empresa {symbol}",
        "sector": str(int(symbol[1:]) // 2), "activity": "a", "end": "2026-09-30",
        "times_profit": 20.0, "cash_yield": 0.04, "growth": 0.1, "yearly_growth": 0.1,
        "margin": 0.2, "return": 0.15, "debt_years": 1.0,
        "yearly_revenue": [1e9] * 4, "yearly_profit": [1e8] * 4,
    } | changes  # fmt: skip


def test_the_shortlist_wants_growth_quality_and_a_fair_price():
    found = [candidate(f"C{i}") for i in range(30)]
    best = candidate("C90", yearly_growth=0.3, times_profit=10.0) | {"return": 0.3}
    dear, wrong = candidate("C91", times_profit=80.0), candidate("C92", times_profit=0.02)
    listed = [c["symbol"] for c in companies.shortlist([*found, best, dear, wrong])]
    assert listed[0] == "C90"
    assert len(listed) == companies.SHORTLIST
    assert not {"C91", "C92"} & set(listed)


# --- The money ------------------------------------------------------------------------


def steady(extra: int = 1) -> tuple[dict, list[date]]:
    """Prices that always go up a little, so the rules want everything they can hold."""
    size = engine.HISTORY_DAYS + extra
    days = [DAY + timedelta(days=i - engine.HISTORY_DAYS + 1) for i in range(size)]
    parts = (*engine.WEIGHTS, CASH)
    return {d: dict.fromkeys(parts, 100 + i * 0.01) for i, d in enumerate(days)}, days


def order(symbol: str) -> dict:
    return {
        "symbol": symbol, "cik": int(symbol[1:]) + 1, "name": f"Empresa {symbol}",
        "sector": "1", "times_profit": 20.0, "reason": "crece", "risk": "se frena",
        "limits": {"growth": 0.0, "margin": 0.1, "debt_years": 3.0},
    }  # fmt: skip


def account(names=NAMES[:6]) -> engine.State:
    state = engine.new_state(DAY, 10_000)
    state.companies = companies.new_companies(state)
    state.companies["orders"] = [order(s) for s in names]
    state.companies["shortlist"] = [candidate(s) for s in NAMES]
    state.companies["new_shortlist"] = True
    return state


def advance(state, closes, days, prices=None) -> list[str]:
    flat = {s: dict.fromkeys(days, 50.0) for s in NAMES}
    fund = {STOCKS: {d: closes[d][STOCKS] for d in closes}}
    return engine.advance(state, closes, companies=companies.Part(fund | flat | (prices or {})))


def in_shares(state) -> float:
    return (state.values[STOCKS] + state.in_companies) / state.equity


def test_the_money_comes_from_the_part_in_shares():
    closes, days = steady()
    plain = engine.new_state(DAY, 10_000)
    engine.advance(plain, closes)
    state = account()
    events = advance(state, closes, days)
    assert len(state.companies["open"]) == 6
    assert state.in_companies / state.equity == pytest.approx(0.12, abs=0.001)
    assert in_shares(state) == pytest.approx(in_shares(plain), abs=0.001)
    assert sum(state.values.values()) + state.in_companies == pytest.approx(state.equity)
    assert any("empresas y trades" in e for e in events)


def test_a_change_of_trend_does_not_sell_them():
    closes, days = steady(60)
    for i, day in enumerate(days[-58:]):
        closes[day] = closes[day] | {STOCKS: 102.75 * 0.996 ** (i + 1)}  # 21% in 58 days
    state = account()
    advance(state, closes, days)
    assert not state.braked
    assert len(state.companies["open"]) == 6
    assert state.values[STOCKS] / state.equity < 0.05


def test_they_compound_and_are_compared():
    closes, days = steady(3)
    up = {"C0": {d: 50.0 * (1.1 if d > days[-3] else 1) for d in days}}
    state = account()
    advance(state, closes, days, up)
    index = state.companies["index"]
    assert index["companies"] == pytest.approx((1 + 0.1 / 6) * 0.999, rel=1e-4)
    assert index["shortlist"] == pytest.approx((1 + 0.1 / 8) * 0.999, rel=1e-4)
    assert index["fund"] == pytest.approx(closes[days[-1]][STOCKS] / closes[days[-3]][STOCKS])
    assert "3 a 5 años" in chooser.summary(state)


def test_the_brake_sells_them_and_asks_for_a_new_choice():
    closes, days = steady(2)
    state = account()
    advance(state, {d: closes[d] for d in days[:-1]}, days)
    state.braked = True
    state.companies["reviewed"] = "2026-12-23"
    advance(state, closes, days)
    assert state.in_companies == 0
    assert state.companies["reviewed"] is None
    assert state.equity == pytest.approx(state.values[CASH])


def test_the_insurance_covers_them_too():
    closes, days = steady(2)
    state = account()
    closes = {d: closes[d] for d in days}
    advance(state, {d: closes[d] for d in days[:-1]}, days)
    state.peak = state.equity / 0.72  # 28% under its peak
    advance(state, closes, days)
    assert in_shares(state) < 0.12
    assert state.companies["open"]


def test_turning_it_off_sells_at_the_next_close():
    closes, days = steady(2)
    state = account()
    advance(state, {d: closes[d] for d in days[:-1]}, days)
    state.companies["stopped"] = True
    advance(state, closes, days)
    assert not state.companies["open"]
    assert len(state.companies["closed"]) == 6


def test_a_broken_limit_sells_and_a_winner_is_trimmed():
    closes, days = steady(2)
    state = account()
    advance(state, {d: closes[d] for d in days[:-1]}, days)
    first, second = state.companies["open"][:2]
    first["leaving"] = "gana menos"
    second["value"] *= 3
    second["trim"] = True
    advance(state, closes, days)
    assert state.companies["closed"][0]["why"] == "gana menos"
    assert second["value"] / state.equity == pytest.approx(companies.MAX_SIZE, abs=0.0002)


def test_an_impossible_price_stops_the_day():
    closes, days = steady(2)
    state = account()
    advance(state, {d: closes[d] for d in days[:-1]}, days)
    with pytest.raises(engine.PriceError):
        advance(state, closes, days, {"C0": {d: 50.0 if d < days[-1] else 5.0 for d in days}})


def test_an_account_without_companies_is_the_same_as_before():
    closes, days = steady(5)
    one, other = engine.new_state(DAY, 10_000), engine.new_state(DAY, 10_000)
    engine.advance(one, closes)
    other.companies = companies.new_companies(other)
    advance(other, closes, days)
    assert one.values == other.values


# --- The choice -----------------------------------------------------------------------


def pick(symbol: str, **changes) -> dict:
    return {
        "simbolo": symbol, "motivo": "crece", "riesgo": "se frena",
        "ventas_minimo": 0, "margen_minimo": 10, "deuda_maxima": 3,
    } | changes  # fmt: skip


@pytest.mark.parametrize(
    "bad",
    [
        {"simbolo": "GME"},
        {"ventas_minimo": 50},  # already broken
        {"deuda_maxima": 0.5},
        {"motivo": " "},
    ],
)
def test_leaves_out_what_breaks_the_rules(bad):
    options = [candidate(s) for s in NAMES]
    answer = {"elegidas": [pick("C0") | bad, pick("C2")]}
    orders, refused = chooser.check(answer, {"open": []}, options, 6)
    assert [o["symbol"] for o in orders] == ["C2"]
    assert len(refused) == 1


def test_two_per_sector_and_no_more_than_the_free_places():
    options = [candidate(s, sector="7" if s < "C3" else s) for s in NAMES]
    answer = {"elegidas": [pick(s) for s in NAMES]}
    orders, refused = chooser.check(answer, {"open": []}, options, 4)
    assert [o["symbol"] for o in orders] == ["C0", "C1", "C3", "C4"]
    assert len(refused) == 4


def test_the_status_says_which_places_are_empty_and_why():
    state = account(["C0"])
    state.companies["notes"] = [{"day": "2026-12-26", "reading": "l", "refused": ["C9: caro"]}]
    summary = chooser.summary(state)
    assert "Lugares libres: 5 de 6" in summary
    assert "Quedó afuera C9: caro" in summary
    assert "La vende si" not in summary
    assert "La vende si" in chooser.summary(state, plans=True)


def test_no_limit_can_be_written_to_never_sell():
    given = pick("C0", ventas_minimo=-90, margen_minimo=-50, deuda_maxima=99)
    options = [candidate("C0")]
    ((written,), _) = chooser.check({"elegidas": [given]}, {"open": []}, options, 6)
    assert written["limits"] == companies.LOOSEST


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
            usage=SimpleNamespace(input_tokens=5_000, output_tokens=5_000),
        )


def sec(changes=None, codes=None):
    """Eight companies that pass. ``changes`` replaces the report of one, by number."""

    def fetch(path: str):
        if "frames" in path:
            return {"data": [{"cik": i + 1, "val": 1e9 - i} for i in range(balances.LARGEST)]}
        cik = int(path.split("CIK")[1][:10])
        if cik > len(NAMES):
            return None
        if "submissions" in path:
            code = (codes or {}).get(cik, f"{(cik + 1) // 2 + 20}00")
            return {"name": f"Empresa {cik}", "tickers": [f"C{cik - 1}"], "sic": code}
        return filing(**(changes or {}).get(cik, {}))

    return fetch


def quotes(symbols, _since):
    return dict.fromkeys(symbols, (59.2, 1.0))  # twenty times the profit


def review(state, client, fetch=None, now=NIGHT):
    return chooser.choose(state, client, now, fetch or sec(), quotes, lambda: None)


def empty() -> engine.State:
    state = engine.new_state(DAY, 10_000)
    state.companies = companies.new_companies(state)
    return state


def test_chooses_once_and_writes_the_plan_down():
    state, client = empty(), Client({"lectura": "l", "elegidas": [pick(s) for s in NAMES[:6]]})
    events = review(state, client)
    assert len(state.companies["orders"]) == 6
    assert "Riesgo: se frena" in events[1]
    state.companies["orders"] = []
    assert review(state, client) == []
    assert len(client.asked) == 1
    assert state.companies["spent"]["2026-12"] == pytest.approx(0.12)
    assert "20.0" in client.asked[0]["messages"][0]["content"]


def test_a_split_after_the_report_does_not_make_it_look_cheap():
    reports, passed = chooser.read_reports({}, DAY, sec())
    found = chooser.candidates(reports, passed, sec(), lambda s, _: dict.fromkeys(s, (5.92, 10.0)))
    assert found[0]["times_profit"] == pytest.approx(20)


def test_leaves_out_banks_and_insurers():
    reports, passed = chooser.read_reports({}, DAY, sec())
    found = chooser.candidates(reports, passed, sec(codes={1: "6331", 2: "6021"}), quotes)
    assert [c["symbol"] for c in found] == NAMES[2:]


def held() -> engine.State:
    closes, days = steady()
    state = account()
    advance(state, closes, days)
    state.companies["reviewed"] = "2026-08-21"
    return state


def test_the_review_sells_only_for_what_was_written():
    state = held()
    losing = {"NetIncomeLoss": {"USD": flow(0.05)}}
    client = Client({"lectura": "l", "elegidas": [pick("C6")]})
    events = review(state, client, sec({1: losing}))
    leaving = [c["symbol"] for c in state.companies["open"] if "leaving" in c]
    assert leaving == ["C0"]
    assert "gana 5% de lo que vende" in events[1]
    assert [o["symbol"] for o in state.companies["orders"]] == ["C6"]


def test_without_changes_nobody_is_asked():
    state, client = held(), Client({})
    assert "No cambia nada" in review(state, client)[-1]
    assert not client.asked
    assert state.companies["reviewed"] == "2026-12-23"


def test_a_company_that_left_the_market_is_sold():
    state = held()
    state.companies["open"][0]["silent"] = chooser.GONE
    review(state, Client({"lectura": "l", "elegidas": []}))
    assert state.companies["open"][0]["leaving"] == "ya no cotiza"


def test_a_rejected_answer_changes_nothing_but_the_bill():
    state = held()
    state.companies["open"][0]["silent"] = chooser.GONE
    with pytest.raises(PlanError):
        review(state, Client({}, "refusal"))
    assert "leaving" not in state.companies["open"][0]
    assert state.companies["reviewed"] == "2026-08-21"
    assert state.companies["spent"]["2026-12"] > 0


@pytest.mark.parametrize(
    ("reviewed", "today", "expected"),
    [
        (None, DAY, True),
        ("2026-11-19", date(2026, 11, 19), False),
        ("2026-11-19", date(2026, 11, 20), True),
        ("2026-11-20", DAY, False),
        ("2026-12-23", date(2027, 2, 19), False),
        ("2026-12-23", date(2027, 2, 20), True),
    ],
)
def test_reviews_when_the_quarterly_reports_are_in(reviewed, today, expected):
    state = empty()
    state.companies["reviewed"] = reviewed
    assert chooser.is_due(state, today) == expected


def test_one_monthly_limit_for_everything():
    state = empty()
    state.trader = {"spent": {"2026-12": trader.MONTHLY_LIMIT}}
    client = Client({})
    with pytest.raises(PlanError, match="gastaron"):
        review(state, client)
    assert not client.asked


def test_turning_it_on_and_off(tmp_path, capsys):
    path, env = tmp_path / "estado.json", tmp_path / ".env"
    env.write_text("")
    cli.save(path, engine.new_state(DAY, 10_000))

    def run(command):
        return chooser.main([command, "--state", str(path), "--env", str(env)])

    assert run("elegir") == 0  # it was never turned on
    run("prender")
    assert cli.load(path).companies["stopped"] is False
    with pytest.raises(SystemExit, match="ANTHROPIC"):
        run("elegir")
    run("apagar")
    assert cli.load(path).companies["stopped"] is True
    assert cli.main(["detalle", "--state", str(path), "--env", str(env)]) == 0
    assert "APAGADA" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="SEC_CONTACTO"):
        run("contacto")


def test_the_contact_of_the_sec_is_required_and_has_no_accents():
    given = {balances.CONTACT_NAME: "Ana Pérez ana@ejemplo.com"}
    assert chooser.contact(given) == "Ana Perez ana@ejemplo.com"
    with pytest.raises(PlanError):
        chooser.contact({})
