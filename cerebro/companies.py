"""Good companies kept for years, inside the same account. No clock, network or files.

A fixed rule leaves twenty of the largest companies of the United States, looking at
what they report and at the price paid for it, never at the chart. A model picks six
(``chooser.py``). Each one is bought with the figures that would make it be sold
already written. A lower price is not a reason to sell.

The money comes from what the rules of ``engine.py`` want in shares, so the total in
shares doesn't grow, and the same insurance covers it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cerebro.engine import CASH, MIN_CHANGE, STOCKS, PriceError, State, insurance

if TYPE_CHECKING:
    from datetime import date

    from cerebro.balances import Report

    Prices = dict[str, dict[date, float]]

COUNT = 6
SIZE = 0.02  # of the account, for each company
# The rules keep at least 13.5% of what they manage in shares, 12.15% of the account
# while the model that trades is on. So a change of trend never sells a company.
# At the riskier level it is 10.8%: still inside MIN_CHANGE, so they stay too.
SHARE = COUNT * SIZE
MAX_SIZE = 0.04  # one that grows past it is trimmed at the next review
PER_SECTOR = 2
SHORTLIST = 20
COST = 0.001  # each side: Alpaca charges no commission, this is the spread
MAX_DAILY_MOVE = 0.60
# The loosest limits a pick may have, so none can be written to never sell.
LOOSEST = {"growth": -0.05, "margin": 0.0, "debt_years": 8.0}

# What a company has to show to be considered. Written before looking at any result.
MIN_YEARLY_GROWTH = 0.05  # of sales, over three years
MIN_RETURN = 0.07  # yearly profit against everything it owns
MAX_DEBT_YEARS = 4.0  # debt against the cash the business makes in a year
PRICE_RANGE = (5.0, 40.0)  # times the yearly profit; under it, the data is likely wrong
FINANCE = range(6000, 6800)  # banks, insurers, funds and real estate report differently


def new_companies(state: State) -> dict[str, Any]:
    return {
        "since": state.last_day,
        "reviewed": None,
        "stopped": False,
        "orders": [],
        "open": [],
        "closed": [],
        "shortlist": [],
        "notes": [],
        "spent": {},
        # What 1 became in the companies, in the fund and in the whole shortlist.
        "index": {"companies": 1.0, "fund": 1.0, "shortlist": 1.0},
        "started": None,
        "basket": {},
    }


# --- The rule ------------------------------------------------------------------------


def figures(report: Report) -> dict[str, float]:
    return {
        "growth": report.revenue / report.revenue_before - 1,
        "yearly_growth": (report.yearly_revenue[-1] / report.yearly_revenue[0])
        ** (1 / (len(report.yearly_revenue) - 1))
        - 1,
        "margin": report.profit / report.revenue,
        "return": report.profit / report.assets,
        "debt_years": report.debt / report.operating_cash if report.operating_cash > 0 else 99.0,
    }


def good(report: Report) -> bool:
    """Whether the business passes, before looking at its price."""
    if min(report.revenue_before, *report.yearly_revenue) <= 0:
        return False
    shown = figures(report)
    return (
        shown["yearly_growth"] >= MIN_YEARLY_GROWTH
        and shown["growth"] > 0
        and min(report.profit, report.free_cash, *report.yearly_profit[1:]) > 0
        and shown["return"] >= MIN_RETURN
        and shown["debt_years"] <= MAX_DEBT_YEARS
    )


def shortlist(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The twenty that do best adding their places in growth, quality and price."""
    priced = [c for c in found if PRICE_RANGE[0] <= c["times_profit"] <= PRICE_RANGE[1]]
    places = dict.fromkeys((c["symbol"] for c in priced), 0)
    for key, sign in (("yearly_growth", -1), ("return", -1), ("times_profit", 1)):
        for place, company in enumerate(sorted(priced, key=lambda c: sign * c[key])):
            places[company["symbol"]] += place
    return sorted(priced, key=lambda c: (places[c["symbol"]], c["symbol"]))[:SHORTLIST]


def broken(limits: dict[str, float], shown: dict[str, float]) -> str | None:
    """Which of the limits written before buying isn't met any more."""
    if shown["growth"] < limits["growth"]:
        return (
            f"sus ventas cambiaron {shown['growth']:+.0%} y el límite era {limits['growth']:+.0%}"
        )
    if shown["margin"] < limits["margin"]:
        return f"gana {shown['margin']:.0%} de lo que vende y el límite era {limits['margin']:.0%}"
    if shown["debt_years"] > limits["debt_years"]:
        return (
            f"debe {shown['debt_years']:.1f} años de su caja y el límite era "
            f"{limits['debt_years']:.1f}"
        )
    return None


def tighten(limits: dict[str, float]) -> dict[str, float]:
    return {
        "growth": max(limits["growth"], LOOSEST["growth"]),
        "margin": max(limits["margin"], LOOSEST["margin"]),
        "debt_years": min(limits["debt_years"], LOOSEST["debt_years"]),
    }


# --- The money -----------------------------------------------------------------------


def planned(state: State, shares: float) -> float:
    """How much of the account is or will be in companies, given what the rules want in shares."""
    mine = state.companies
    if mine is None or mine["stopped"] or state.braked:
        return 0.0
    held = sum(c["value"] for c in mine["open"] if not c.get("leaving")) / state.equity
    coming = len(mine["orders"]) * SIZE * insurance(state.drawdown)
    return float(min(held + coming, shares))


def grow(state: State, previous: date, day: date, prices: Prices) -> list[str]:
    """Move the companies, and what they are compared with, from one close to the next."""
    mine = state.companies
    if mine is None:
        return []
    names = {STOCKS} | {c["symbol"] for c in mine["open"]} | set(mine["basket"])
    growth = {s: _growth(s, prices.get(s, {}), previous, day) for s in names}
    before = sum(c["value"] for c in mine["open"])
    for company in mine["open"]:
        change = growth[company["symbol"]]
        company["value"] *= change or 1.0
        company["silent"] = 0 if change else company["silent"] + 1
    if before:
        _index(mine, "companies", sum(c["value"] for c in mine["open"]) / before)
        _index(mine, "fund", growth[STOCKS] or 1.0)
    if before and mine["basket"]:
        whole = sum(mine["basket"].values())
        mine["basket"] = {s: v * (growth[s] or 1.0) for s, v in mine["basket"].items()}
        _index(mine, "shortlist", sum(mine["basket"].values()) / whole)
    return [
        f"{day}: {c['symbol']} lleva {c['silent']} ruedas sin precio. Puede que la hayan comprado."
        for c in mine["open"]
        if c["silent"] == 5
    ]


def _growth(symbol: str, prices: dict[date, float], previous: date, day: date) -> float | None:
    if previous not in prices or day not in prices:
        return None  # halted, or gone: it keeps its last value
    change = prices[day] / prices[previous]
    if abs(change - 1) > MAX_DAILY_MOVE:
        raise PriceError(f"{symbol} se movió {change - 1:+.0%} el {day}")
    return change


def _index(mine: dict[str, Any], name: str, change: float) -> None:
    mine["index"][name] *= change


def trade(state: State, room: float, day: date) -> list[str]:
    """Sell and buy at the close, after the rest of the account.

    ``room`` is the part of the account that the rules want in shares.
    """
    mine = state.companies
    if mine is None:
        return []
    events = []
    everything = mine["stopped"] or state.braked or room == 0
    for company in list(mine["open"]):
        reason = company.get("leaving") or ("se cerró esta parte" if everything else None)
        if reason:
            events.append(_leave(state, company, reason, day))
    if everything:
        # After the brake, whoever re-arms it wants a new choice.
        mine["orders"], mine["basket"], mine["reviewed"] = [], {}, None
        return events

    held = sum(c["value"] for c in mine["open"])
    limit = room * state.equity
    if held > limit + MIN_CHANGE * state.equity:
        for company in mine["open"]:
            _reduce(state, company, company["value"] * (1 - limit / held))
        events.append(f"{day}: el seguro achicó las empresas a USD {limit:,.2f}")
    for company in mine["open"]:
        if company.pop("trim", None) and company["value"] > MAX_SIZE * state.equity:
            _reduce(state, company, company["value"] - MAX_SIZE * state.equity)
            events.append(f"{day}: {company['symbol']} había pasado el {MAX_SIZE:.0%} y se recortó")

    orders, mine["orders"] = mine["orders"], []
    wanted = SIZE * state.equity * insurance(state.drawdown)
    free = limit - sum(c["value"] for c in mine["open"])
    paid = min(wanted, min(state.values[CASH], free) / len(orders)) if orders else 0.0
    if paid > 0:
        for order in orders:
            state.values[CASH] -= paid
            mine["open"].append(
                order
                | {"day": day.isoformat(), "paid": paid, "value": paid * (1 - COST), "silent": 0}
            )
            events.append(
                f"{day}: compró {order['name']} ({order['symbol']}) por USD {paid:,.2f}, para "
                f"tenerla años. {order['reason']}"
            )
        total = sum(c["value"] for c in mine["open"])
        _index(mine, "companies", 1 - paid * len(orders) * COST / total)
        mine["started"] = mine["started"] or day.isoformat()
    _refresh_basket(mine)
    return events


def _reduce(state: State, company: dict[str, Any], amount: float) -> None:
    mine = state.companies
    assert mine is not None
    _index(mine, "companies", 1 - amount * COST / sum(c["value"] for c in mine["open"]))
    company["paid"] *= 1 - amount / company["value"]
    company["value"] -= amount
    state.values[CASH] += amount * (1 - COST)


def _leave(state: State, company: dict[str, Any], reason: str, day: date) -> str:
    mine = state.companies
    assert mine is not None
    got = company["value"] * (1 - COST)
    total = sum(c["value"] for c in mine["open"])
    _index(mine, "companies", 1 - company["value"] * COST / total)
    state.values[CASH] += got
    mine["open"].remove(company)
    gain = got / company["paid"] - 1
    kept = ("symbol", "name", "reason", "limits", "day")
    mine["closed"].append(
        {k: company[k] for k in kept}
        | {"closed": day.isoformat(), "why": reason, "gain": gain, "dollars": got - company["paid"]}
    )
    return f"{day}: vendió {company['name']} ({company['symbol']}), {gain:+.1%}: {reason}"


def _refresh_basket(mine: dict[str, Any]) -> None:
    """The shortlist in equal parts, changed at each review and paying the same costs."""
    names = [c["symbol"] for c in mine["shortlist"]]
    if not mine["started"] or not names or not mine.pop("new_shortlist", False):
        return
    old = mine["basket"]
    whole = sum(old.values()) or 1.0
    new = dict.fromkeys(names, 1 / len(names))
    moved = sum(abs(new.get(s, 0.0) - old.get(s, 0.0) / whole) for s in new.keys() | old.keys())
    _index(mine, "shortlist", 1 - moved * COST)
    mine["basket"] = new


def comparison(mine: dict[str, Any]) -> str:
    index = mine["index"]
    return (
        f"Desde el {mine['started']}: las empresas {index['companies'] - 1:+.1%}, el fondo del "
        f"S&P 500 {index['fund'] - 1:+.1%}, las {SHORTLIST} del filtro "
        f"{index['shortlist'] - 1:+.1%}. Hacen falta de 3 a 5 años para juzgarlo."
    )


class Part:
    """What ``engine.advance`` needs to carry the companies from day to day."""

    def __init__(self, prices: Prices) -> None:
        self.prices = prices

    def grow(self, state: State, previous: date, day: date) -> list[str]:
        return grow(state, previous, day, self.prices)

    def planned(self, state: State, room: float) -> float:
        return planned(state, room)

    def trade(self, state: State, room: float, day: date) -> list[str]:
        return trade(state, room, day)
