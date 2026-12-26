"""What the model may trade on, and what it learns from. No clock, network or files.

Each strategy has a condition that the code can check, so its name means something
and its results can be compared. None is proven to win: they are well-known ideas,
written before their first trade and without looking at which did best in the past.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cerebro import bets

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import date

    Days = dict[date, dict[str, float]]

GOOD, MIXED, BAD = "favorable", "mixto", "adverso"
STOCKS = "SPY"
LEADERS = 7  # of the list
MONTH, QUARTER = 21, 63
# The exit of a trend trade follows the highest close from this many daily ranges.
TRAIL_RANGES = 3
TREND_SESSIONS = 60
# A strategy with this many closed trades that loses to the list stops being used.
PAUSE_AFTER = 20
PAUSE_T = -1.0


@dataclass(frozen=True)
class Strategy:
    when: str
    avoid: str
    markets: tuple[str, ...]
    fits: Callable[[dict[str, Any]], bool]
    # Without these two it is a trend trade: no target, and an exit that goes up.
    sessions: tuple[int, int] | None = None
    reward: float = 0.0  # what it looks for, at least, against what it risks

    @property
    def trend(self) -> bool:
        return self.sessions is None


STRATEGIES = {
    "retroceso": Strategy(
        "viene subiendo (arriba de su promedio de 200), bajó 3% o más desde su cierre máximo de "
        "60 ruedas y quedó a menos de 3% de su promedio de 20 o de 50",
        "si la baja viene con volumen alto",
        (GOOD, MIXED),
        lambda m: (
            m["over_200"] > 0
            and m["from_high"] <= -0.03
            and min(abs(m["over_20"]), abs(m["over_50"])) < 0.03
        ),
    ),
    "ruptura": Strategy(
        "cierra en su máximo de 60 ruedas con volumen de 1,3 veces lo normal o más",
        "si ya subió mucho de golpe y el stop razonable queda demasiado lejos",
        (GOOD, MIXED),
        lambda m: m["from_high"] >= 0 and m["volume"] >= 1.3,
    ),
    "lider": Strategy(
        f"está entre los {LEADERS} de la lista que más subieron en 3 meses y arriba de su "
        "promedio de 50",
        "si ya se está frenando",
        (GOOD, MIXED),
        lambda m: 0 < m["rank"] <= LEADERS and m["over_50"] > 0,
    ),
    "rebote": Strategy(
        "cayó rápido (RSI de 14 en 35 o menos) dentro de una suba larga (arriba de su promedio "
        "de 200)",
        "si la caída parece el comienzo de algo peor y no un exceso",
        (GOOD, MIXED),
        lambda m: m["rsi"] <= 35 and m["over_200"] > 0,
        sessions=(2, 7),
        reward=1.0,
    ),
    "refugio": Strategy(
        "la bolsa está floja y esto subió más que SPY en el último mes, arriba de su promedio "
        "de 50",
        "si subió solo por un salto de un día",
        (MIXED, BAD),
        lambda m: m["month"] > m["stocks_month"] and m["over_50"] > 0,
        sessions=(5, 20),
        reward=1.5,
    ),
}


def manual() -> str:
    """The strategies as the model reads them."""
    lines = []
    for name, s in STRATEGIES.items():
        exit_ = "de tendencia"
        if s.sessions:
            exit_ = (
                f"con objetivo a {s.reward:g} veces la distancia del stop o más, y plazo de "
                f"{s.sessions[0]} a {s.sessions[1]} ruedas"
            )
        lines.append(
            f"- {name} ({exit_}): {s.when}. Evitala {s.avoid}. Mercado {' o '.join(s.markets)}."
        )
    return "\n".join(lines)


# --- The market --------------------------------------------------------------------


def measures(bars: dict[str, Days], names: list[str]) -> dict[str, dict[str, Any]]:
    """What the conditions look at. Only ``names`` are ranked: the others are references."""
    found = {symbol: _measure([days[d] for d in sorted(days)]) for symbol, days in bars.items()}
    order = sorted(names, key=lambda s: -found[s]["quarter"])
    for symbol, m in found.items():
        m["stocks_month"] = found[STOCKS]["month"]
        m["rank"] = order.index(symbol) + 1 if symbol in order else 0
    return found


def _measure(rows: list[dict[str, float]]) -> dict[str, Any]:
    closes = [r["c"] for r in rows]
    last = closes[-1]
    over = {n: last / statistics.fmean(closes[-n:]) - 1 for n in (20, 50, 200)}
    return {
        "over_20": over[20],
        "over_50": over[50],
        # Without enough history there is no long average to be over.
        "over_200": over[200] if len(closes) >= 200 else 0.0,
        "month": last / closes[-min(MONTH + 1, len(closes))] - 1,
        "quarter": last / closes[-min(QUARTER + 1, len(closes))] - 1,
        "from_high": last / max(closes[-60:]) - 1,
        "volume": rows[-1]["v"] / (statistics.fmean(r["v"] for r in rows[-50:]) or 1.0),
        "rsi": rsi(closes),
        "range": daily_range(rows),
    }


def rsi(closes: list[float], days: int = 14) -> float:
    moves = [b - a for a, b in zip(closes[-days - 1 : -1], closes[-days:], strict=True)]
    up, down = sum(m for m in moves if m > 0), -sum(m for m in moves if m < 0)
    return 100 * up / (up + down) if up + down else 50.0


def daily_range(rows: list[dict[str, float]], days: int = 14) -> float:
    """How much it moves in a normal day, gaps included, against its price."""
    pairs = zip(rows[-days:], rows[-days - 1 : -1], strict=True)
    ranges = [max(r["h"], before["c"]) - min(r["l"], before["c"]) for r, before in pairs]
    return statistics.fmean(ranges) / rows[-1]["c"]


def market(found: dict[str, dict[str, Any]]) -> str:
    """The state of the market: a fixed rule, so nobody argues it into something else."""
    wide = _share_over(found, "over_50")
    up = found[STOCKS]["over_200"] > 0
    if up and wide >= 0.5:
        return GOOD
    if not up and wide < 0.4:
        return BAD
    return MIXED


def overview(found: dict[str, dict[str, Any]], resting: set[str]) -> dict[str, Any]:
    """The whole market in a few numbers, to read before looking at any name."""
    ranked = sorted((s for s in found if found[s]["rank"]), key=lambda s: found[s]["rank"])
    state = market(found)
    return {
        "estado": state,
        "parte_de_la_lista_arriba_de_su_promedio": {
            "50": f"{_share_over(found, 'over_50'):.0%}",
            "200": f"{_share_over(found, 'over_200'):.0%}",
        },
        "referencias": {
            s: {
                "1_mes": f"{m['month']:+.1%}",
                "3_meses": f"{m['quarter']:+.1%}",
                "contra_promedio_200": f"{m['over_200']:+.1%}",
                "rsi_14": round(m["rsi"]),
            }
            for s, m in found.items()
            if not m["rank"]
        },
        "mas_fuertes_en_3_meses": ranked[:LEADERS],
        "mas_flojos_en_3_meses": ranked[-LEADERS:],
        "cumplen_la_condicion": {
            name: [s for s in ranked if strategy.fits(found[s])]
            for name, strategy in STRATEGIES.items()
            if state in strategy.markets and name not in resting
        },
    }


def _share_over(found: dict[str, dict[str, Any]], measure: str) -> float:
    listed = [m for m in found.values() if m["rank"]]
    return sum(m[measure] > 0 for m in listed) / len(listed) if listed else 0.0


# --- Orders -------------------------------------------------------------------------


def objection(
    order: dict[str, Any], measured: dict[str, Any], state: str, resting: set[str]
) -> str | None:
    """Why an order isn't the strategy it says it is, if it isn't."""
    name = order["strategy"]
    strategy = STRATEGIES.get(name)
    if strategy is None:
        return "no usa una estrategia del manual"
    if name in resting:
        return f"{name} está en pausa"
    if state not in strategy.markets:
        return f"{name} no va con un mercado {state}"
    if not strategy.fits(measured):
        return f"no cumple la condición de {name}"
    return _exit_objection(order, name, strategy)


def _exit_objection(order: dict[str, Any], name: str, strategy: Strategy) -> str | None:
    if strategy.sessions is None:
        return None
    if order["target"] is None or order["max_sessions"] is None:
        return f"{name} necesita objetivo y plazo"
    if not strategy.sessions[0] <= order["max_sessions"] <= strategy.sessions[1]:
        return f"el plazo de {order['max_sessions']} ruedas no es de {name}"
    if order["target"] - order["last"] < strategy.reward * (order["last"] - order["stop"]) * 0.999:
        return f"busca ganar poco para lo que arriesga {name}"
    return None


def exits(order: dict[str, Any], measured: dict[str, Any]) -> dict[str, Any]:
    """How a trend trade leaves. Fixed here, before it starts, and not by the model."""
    if not STRATEGIES[order["strategy"]].trend:
        return {"trail": None}
    # Never tighter than the first stop, so the most it can lose is still that one.
    trail = max(TRAIL_RANGES * measured["range"], 1 - order["stop"] / order["last"])
    return {"target": None, "max_sessions": TREND_SESSIONS, "trail": trail}


# --- What it learns ------------------------------------------------------------------


def results(trader: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """How each strategy did. Of the closed trades, only this goes back to the model."""
    table = {}
    for name in STRATEGIES:
        closed = [t for t in bets.of_this_version(trader) if t["strategy"] == name]
        extra = [t["gain"] - t["list"] for t in closed]
        won = [t["gain"] for t in closed if t["gain"] > 0]
        lost = [t["gain"] for t in closed if t["gain"] <= 0]
        table[name] = {
            "count": len(closed),
            "won": len(won),
            "when_right": statistics.fmean(won) if won else 0.0,
            "when_wrong": statistics.fmean(lost) if lost else 0.0,
            "extra": statistics.fmean(extra) if extra else 0.0,
            "dollars": sum(t["dollars"] for t in closed),
            # Once is enough: a trade that was still open can't bring it back.
            "paused": any(
                bets.t_statistic(extra[:n]) <= PAUSE_T for n in range(PAUSE_AFTER, len(extra) + 1)
            ),
        }
    return table


def paused(trader: dict[str, Any]) -> set[str]:
    return {name for name, r in results(trader).items() if r["paused"]}
