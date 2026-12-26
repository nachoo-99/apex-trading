"""What companies report to the SEC, the regulator of the United States. It only reads.

The data is official and free. The SEC asks every program to say who runs it, so the
name and email come from ``.env`` and are never written in the code.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

URL = "https://data.sec.gov"
CONTACT_NAME = "SEC_CONTACTO"
PAUSE_SECONDS = 0.25  # the SEC allows ten requests per second
ATTEMPTS = 4
LARGEST = 400  # by yearly profit
FORMS = {"10-K", "10-K/A", "10-Q", "10-Q/A"}
MAX_AGE = timedelta(days=200)  # of the last quarter: older means it stopped reporting
YEARS = 3

REVENUE = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
]
PROFIT = ["NetIncomeLoss", "ProfitLoss"]
OPERATING_CASH = [
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
]
INVESTED = [
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
    "PaymentsToAcquireOtherPropertyPlantAndEquipment",
]
SHARES = [
    "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
    "WeightedAverageNumberOfSharesOutstandingBasic",
]
DEBT = ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount"]
DEBT_PARTS = [
    ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"],
    ["LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent", "DebtCurrent"],
]


class BalanceError(Exception):
    """The reports can't be read today, so nothing was decided."""


@dataclass
class Report:
    """The last twelve months of a company, and where it comes from."""

    end: str  # last day it covers
    filed: str
    revenue: float
    profit: float
    operating_cash: float
    free_cash: float
    assets: float
    debt: float
    shares: float
    revenue_before: float  # the twelve months before
    yearly_revenue: list[float]  # oldest first, the last four full years
    yearly_profit: list[float]


def sec_fetch(contact: str) -> Callable[[str], dict[str, Any] | None]:
    headers = {"User-Agent": contact}

    def fetch(path: str) -> dict[str, Any] | None:
        """None if the SEC has nothing at that address."""
        for attempt in range(ATTEMPTS):
            time.sleep(PAUSE_SECONDS)
            try:
                request = urllib.request.Request(URL + path, headers=headers)
                with urllib.request.urlopen(request, timeout=60) as response:
                    return dict(json.load(response))
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return None
                if exc.code != 429 and exc.code < 500:
                    raise BalanceError(f"la SEC respondió {exc.code}") from exc
            except (OSError, ValueError):
                pass  # timeouts, dropped connections and cut-off answers
            time.sleep(2**attempt)
        raise BalanceError("la SEC no responde")

    return fetch


def largest(today: date, fetch: Callable[[str], dict[str, Any] | None]) -> list[int]:
    """SEC numbers of the companies that earn the most, from the last two calendar years."""
    profits: dict[int, float] = {}
    for year in (today.year - 2, today.year - 1):
        found = fetch(f"/api/xbrl/frames/us-gaap/NetIncomeLoss/USD/CY{year}.json")
        profits |= {row["cik"]: float(row["val"]) for row in (found or {}).get("data", [])}
    if len(profits) < LARGEST:
        raise BalanceError(f"la SEC trajo solo {len(profits)} empresas")
    return sorted(profits, key=lambda cik: -profits[cik])[:LARGEST]


def report(facts: dict[str, Any], today: date) -> Report | None:
    """None if something it needs is missing or old: a gap is never guessed."""
    given = facts.get("facts", {}).get("us-gaap", {})
    revenue = _flow(given, REVENUE)
    profit = _flow(given, PROFIT)
    cash = _flow(given, OPERATING_CASH)
    if revenue is None or profit is None or cash is None:
        return None
    end = date.fromisoformat(revenue.end)
    if today - end > MAX_AGE or not revenue.end == profit.end == cash.end:
        return None
    if len(revenue.years) < YEARS + 1 or len(profit.years) < YEARS + 1:
        return None
    invested = _flow(given, INVESTED)
    assets = _last(given, ["Assets"], revenue.end)
    shares = _shares(given, revenue.end)
    if assets is None or shares is None or revenue.before is None:
        return None
    return Report(
        end=revenue.end,
        filed=max(revenue.filed, profit.filed, cash.filed),
        revenue=revenue.total,
        profit=profit.total,
        operating_cash=cash.total,
        # A company that doesn't report what it invests has little of it.
        free_cash=cash.total - (invested.total if invested and invested.end == cash.end else 0),
        assets=assets,
        debt=_debt(given, revenue.end, assets),
        shares=shares,
        revenue_before=revenue.before,
        yearly_revenue=revenue.years[-YEARS - 1 :],
        yearly_profit=profit.years[-YEARS - 1 :],
    )


# --- Reading the facts ----------------------------------------------------------------


@dataclass
class _Flow:
    end: str
    filed: str
    total: float  # last twelve months
    before: float | None  # the twelve months before those
    years: list[float]


def _rows(given: dict[str, Any], tag: str, unit: str = "USD") -> list[dict[str, Any]]:
    """One row for each period, as it was last reported: restated figures win."""
    rows: dict[tuple[str | None, str], dict[str, Any]] = {}
    for row in given.get(tag, {}).get("units", {}).get(unit, []):
        key = row.get("start"), row["end"]
        if row["form"] in FORMS and (key not in rows or row["filed"] >= rows[key]["filed"]):
            rows[key] = row
    return list(rows.values())


def _flow(given: dict[str, Any], tags: list[str]) -> _Flow | None:
    """The first tag with the most recent figures and enough years."""
    named = [rows for tag in tags if (rows := _rows(given, tag))]
    # Some changed tag along the way. They are only joined where both say the same.
    joined = [_join(rows, other) for rows in named for other in named if other is not rows]
    found = [flow for rows in [*named, *joined] if (flow := _twelve_months(rows))]
    if not found:
        return None
    newest = max(f.end for f in found)
    recent = [f for f in found if f.end == newest]
    return max(recent, key=lambda f: min(len(f.years), YEARS + 1))


def _join(rows: list[dict[str, Any]], other: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``rows`` plus the periods only ``other`` has, or nothing if they disagree."""
    mine = {(r.get("start"), r["end"]): r["val"] for r in rows}
    theirs = {(r.get("start"), r["end"]): r["val"] for r in other}
    shared = mine.keys() & theirs.keys()
    if not shared or any(abs(mine[k] - theirs[k]) > 0.01 * abs(mine[k]) for k in shared):
        return []
    return rows + [r for r in other if (r.get("start"), r["end"]) not in mine]


def _length(row: dict[str, Any]) -> int:
    return (date.fromisoformat(row["end"]) - date.fromisoformat(row["start"])).days


def _near(one: str, other: str, days: int = 10) -> bool:
    return abs((date.fromisoformat(one) - date.fromisoformat(other)).days) <= days


def _twelve_months(rows: list[dict[str, Any]]) -> _Flow | None:
    """The last full year, plus this year so far, minus the same months of that year."""
    rows = [r for r in rows if r.get("start")]
    years = sorted((r for r in rows if 350 <= _length(r) <= 380), key=lambda r: r["end"])
    # Some report twelve months at every quarter: keep the ones that end like the last 10-K.
    yearly = [r for r in years if r["form"].startswith("10-K")]
    if not yearly:
        return None
    last = yearly[-1]
    chain = [last]
    for row in reversed(yearly[:-1]):
        if _near(row["end"], _day_before(chain[0]["start"])):
            chain.insert(0, row)
    values = [float(r["val"]) for r in chain]

    def same_months(row: dict[str, Any], year: dict[str, Any]) -> dict[str, Any] | None:
        for r in rows:
            if _near(r["start"], year["start"]) and abs(_length(r) - _length(row)) <= 10:
                return r
        return None

    so_far = [
        r
        for r in rows
        if _near(r["start"], _day_after(last["end"])) and r["end"] > last["end"]
        and _length(r) < 350
    ]  # fmt: skip
    if not so_far:
        before = values[-2] if len(values) > 1 else None
        return _Flow(last["end"], last["filed"], values[-1], before, values)
    current = max(so_far, key=lambda r: r["end"])
    past = same_months(current, last)
    if past is None:
        return None
    total = values[-1] + current["val"] - past["val"]
    older = same_months(current, chain[-2]) if len(chain) > 1 else None
    before = values[-2] + past["val"] - older["val"] if older else None
    return _Flow(current["end"], current["filed"], float(total), before, values)


def _day_before(day: str) -> str:
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def _day_after(day: str) -> str:
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def _last(given: dict[str, Any], tags: list[str], end: str) -> float | None:
    for tag in tags:
        for row in _rows(given, tag):
            if row["end"] == end:
                return float(row["val"])
    return None


def _shares(given: dict[str, Any], end: str) -> float | None:
    for tag in SHARES:
        rows = [r for r in _rows(given, tag, "shares") if r["end"] == end and r.get("start")]
        if rows:
            return float(min(rows, key=_length)["val"])
    return None


def _debt(given: dict[str, Any], end: str, assets: float) -> float:
    whole = _last(given, DEBT, end)
    if whole is not None:
        return whole
    parts = [_last(given, tags, end) for tags in DEBT_PARTS]
    if parts[0] is not None:
        return parts[0] + (parts[1] or 0.0)
    # Not reported apart: count everything it owes, which is never less than its debt.
    equity = _last(given, ["StockholdersEquity"], end)
    return assets - equity if equity is not None else assets
