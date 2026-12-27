"""``python -m cerebro.chooser contacto | prender | elegir | apagar``: picks the companies.

Four times a year, once the quarterly reports are in, it reads them again. A company
that broke a limit written when it was bought is sold, and Claude fills the empty
places from the twenty that pass the rule of ``companies.py``. It only gets figures.
"""

from __future__ import annotations

import argparse
import json
import sys
import unicodedata
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cerebro import balances, companies, engine
from cerebro.model import PlanError, ask, closed, connect, read_answer, safe
from cerebro.prices import NEW_YORK, alpaca_fetch, daily_bars
from cerebro.trader import check_budget, pay

if TYPE_CHECKING:
    from collections.abc import Callable

    Sec = Callable[[str], dict[str, Any] | None]
    Quotes = Callable[[list[str], date], dict[str, tuple[float, float]]]

# By these days almost every large company has sent its quarterly report.
SEASONS = ((2, 20), (5, 20), (8, 20), (11, 20))
GONE = 10  # sessions without a price

SYSTEM = f"""\
Elegís empresas para una cuenta simulada, para tenerlas por años. Una regla fija ya dejó las que \
venden más cada año, ganan plata, deben poco y tienen un precio razonable. Vos elegís entre esas.

- Cada una recibe {companies.SIZE:.0%} de la cuenta. Como máximo {companies.PER_SECTOR} por \
sector, contando las que ya están.
- Usá solo los números que recibís. No uses noticias ni lo que recuerdes de la empresa.
- Podés elegir menos que los lugares libres si no te convencen: esa plata queda en el fondo del \
S&P 500, que es contra lo que se mide.
- Buscá negocios que puedan seguir creciendo mucho tiempo sin endeudarse y por los que no se pague \
de más. Desconfiá de un año excepcional que quizá no se repita.

Los límites se fijan ahora y no se cambian. Cada tres meses, con el balance nuevo, la empresa se \
vende si no cumple alguno. Que baje el precio no es motivo. Ponelos donde el motivo de compra deje \
de ser cierto, con lugar para un trimestre flojo:
- "ventas_minimo": cambio de las ventas en doce meses, en % \
({companies.LOOSEST["growth"]:.0%} o más).
- "margen_minimo": ganancia sobre ventas, en % (0 o más).
- "deuda_maxima": deuda medida en años de la caja que genera ({companies.LOOSEST["debt_years"]:g} \
o menos).

Escribí en español rioplatense, claro, para alguien que no es especialista. "motivo" y "riesgo" \
son una o dos oraciones cada uno. "lectura" explica cómo elegiste."""


def contact(env: dict[str, str]) -> str:
    given = env.get(balances.CONTACT_NAME, "").strip()
    if "@" not in given:
        raise PlanError(f"falta {balances.CONTACT_NAME} en .env")
    # A header only takes plain letters, and names have accents.
    return unicodedata.normalize("NFKD", given).encode("ascii", "ignore").decode()


def is_due(state: engine.State, today: date) -> bool:
    mine = state.companies
    if mine is None or mine["stopped"] or state.braked or mine["orders"]:
        return False
    if mine["reviewed"] is None:
        return True
    dates = [date(y, m, d) for y in (today.year - 1, today.year) for m, d in SEASONS]
    return str(mine["reviewed"]) < max(d for d in dates if d <= today).isoformat()


# --- What is there to choose ---------------------------------------------------------


def alpaca_quotes(now: datetime, fetch: Callable[[str], dict[str, Any]]) -> Quotes:
    """For each symbol, its price and how many shares each one became since a day."""

    def quotes(symbols: list[str], since: date) -> dict[str, tuple[float, float]]:
        raw = daily_bars(symbols, since, now, fetch, "raw")
        split = daily_bars(symbols, since, now, fetch, "split")
        found = {}
        for symbol in symbols:
            days = sorted(raw[symbol].keys() & split[symbol].keys())
            if days and now.date() - days[-1] <= timedelta(days=7):
                first, last = days[0], days[-1]
                found[symbol] = (
                    raw[symbol][last]["c"],
                    raw[symbol][first]["c"] / split[symbol][first]["c"],
                )
        return found

    return quotes


def read_reports(
    held: dict[int, str], today: date, sec: Sec
) -> tuple[dict[int, balances.Report], list[int]]:
    """The reports of the held companies, and which of the largest ones pass the rule."""
    reports, passed = {}, []
    for cik in dict.fromkeys([*held, *balances.largest(today, sec)]):
        facts = sec(f"/api/xbrl/companyfacts/CIK{cik:010d}.json")
        report = balances.report(facts, today) if facts else None
        if report is None:
            continue
        good = companies.good(report)
        if good:
            passed.append(cik)
        if good or cik in held:
            reports[cik] = report
    return reports, passed


def candidates(
    reports: dict[int, balances.Report], passed: list[int], sec: Sec, quotes: Quotes
) -> list[dict[str, Any]]:
    """The ones that passed, with name, sector and price, leaving out the financial ones."""
    known = {}
    for cik in passed:
        who = sec(f"/submissions/CIK{cik:010d}.json") or {}
        code = str(who.get("sic") or "")
        if code.isdigit() and int(code) not in companies.FINANCE and who.get("tickers"):
            # Alpaca writes BRK.B where the SEC writes BRK-B.
            symbol = who["tickers"][0].replace("-", ".")
            known[symbol] = (cik, who["name"], code[:2], who.get("sicDescription", ""))
    if not known:
        return []
    since: dict[str, list[str]] = {}
    for symbol, (cik, *_) in known.items():
        since.setdefault(reports[cik].filed, []).append(symbol)
    priced: dict[str, tuple[float, float]] = {}
    for filed, symbols in since.items():
        priced |= quotes(symbols, date.fromisoformat(filed))
    found = []
    for symbol, (cik, name, sector, activity) in known.items():
        if symbol not in priced:
            continue
        price, became = priced[symbol]
        report = reports[cik]
        found.append(
            {
                "symbol": symbol,
                "cik": cik,
                "name": safe(name),
                "sector": sector,
                "activity": safe(activity),
                "end": report.end,
                "times_profit": price * report.shares * became / report.profit,
                "cash_yield": report.free_cash / (price * report.shares * became),
                "yearly_revenue": report.yearly_revenue,
                "yearly_profit": report.yearly_profit,
            }
            | companies.figures(report)
        )
    return found


def build_prompt(mine: dict[str, Any], options: list[dict[str, Any]], free: int) -> str:
    data = {
        "lugares_libres": free,
        "ya_en_la_cuenta": [
            {"empresa": c["name"], "sector": c["sector"]}
            for c in mine["open"]
            if "leaving" not in c
        ],
        "para_elegir": [
            {
                "simbolo": c["symbol"],
                "empresa": c["name"],
                "sector": c["sector"],
                "actividad": c["activity"],
                "balance_hasta": c["end"],
                "ventas_ultimos_12_meses": _percent(c["growth"]),
                "ventas_por_año_3_años": _percent(c["yearly_growth"]),
                "ventas_anuales_millones": [round(v / 1e6) for v in c["yearly_revenue"]],
                "ganancias_anuales_millones": [round(v / 1e6) for v in c["yearly_profit"]],
                "margen": _percent(c["margin"]),
                "ganancia_sobre_activos": _percent(c["return"]),
                "deuda_en_años_de_caja": round(c["debt_years"], 1),
                "precio_en_veces_la_ganancia": round(c["times_profit"], 1),
                "caja_libre_sobre_precio": _percent(c["cash_yield"]),
            }
            for c in options
        ],
    }
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _percent(share: float) -> str:
    return f"{share:.1%}"


def schema(options: list[dict[str, Any]]) -> dict[str, Any]:
    text, number = {"type": "string"}, {"type": "number"}
    pick = closed(
        {
            "simbolo": text | {"enum": [c["symbol"] for c in options]},
            "motivo": text,
            "riesgo": text,
            "ventas_minimo": number,
            "margen_minimo": number,
            "deuda_maxima": number,
        }
    )
    return closed({"lectura": text, "elegidas": {"type": "array", "items": pick}})


def check(
    answer: dict[str, Any], mine: dict[str, Any], options: list[dict[str, Any]], free: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """The picks that respect the rules, and why the others were left out."""
    known = {c["symbol"]: c for c in options}
    sectors = [c["sector"] for c in mine["open"] if "leaving" not in c]
    orders: list[dict[str, Any]] = []
    refused = []
    for given in answer["elegidas"]:
        symbol = given["simbolo"]
        company = known.pop(symbol, None)
        if company is None:
            refused.append(f"{symbol}: no está entre las que quedaban para elegir")
            continue
        limits = companies.tighten(
            {
                "growth": given["ventas_minimo"] / 100,
                "margin": given["margen_minimo"] / 100,
                "debt_years": float(given["deuda_maxima"]),
            }
        )
        reason = safe(given["motivo"])
        problem = companies.broken(limits, company)
        if not reason:
            problem = "no dice el motivo"
        elif sectors.count(company["sector"]) >= companies.PER_SECTOR:
            problem = f"ya hay {companies.PER_SECTOR} de su sector"
        elif len(orders) >= free:
            problem = "ya no hay lugar"
        if problem:
            refused.append(f"{symbol}: {problem}")
            continue
        sectors.append(company["sector"])
        orders.append(
            {k: company[k] for k in ("symbol", "cik", "name", "sector", "times_profit")}
            | {"reason": reason, "risk": safe(given["riesgo"]), "limits": limits}
        )
    return orders, refused


# --- The review ----------------------------------------------------------------------


def choose(
    state: engine.State,
    client: Any,
    now: datetime,
    sec: Sec,
    quotes: Quotes,
    save: Callable[[], None],
) -> list[str]:
    """Read the reports, and write down what to sell and buy at the next close."""
    today = now.astimezone(NEW_YORK).date()
    mine = state.companies
    if mine is None or not is_due(state, today):
        return []
    check_budget(state, now)
    held = {c["cik"]: c["symbol"] for c in mine["open"]}
    reports, passed = read_reports(held, today, sec)
    options = companies.shortlist(candidates(reports, passed, sec, quotes))
    leaving = {}
    for company in mine["open"]:
        report = reports.get(company["cik"])
        reason = companies.broken(company["limits"], companies.figures(report)) if report else None
        if company["silent"] >= GONE:
            reason = "ya no cotiza"
        if reason:
            leaving[company["symbol"]] = reason
    staying = [c for c in mine["open"] if c["symbol"] not in leaving]
    free = companies.COUNT - len(staying)
    left = [c for c in options if c["symbol"] not in held.values()]
    orders: list[dict[str, Any]] = []
    note: dict[str, Any] = {"day": today.isoformat(), "read": len(reports), "passed": len(options)}
    if free and left:
        response = ask(
            client,
            SYSTEM,
            schema(left),
            build_prompt({"open": staying}, left, free),
            effort="high",
        )
        pay(mine, now, response)
        save()  # it was spent even if the answer is rejected below
        answer = read_answer(response)
        orders, refused = check(answer, {"open": staying}, left, free)
        note |= {"reading": safe(answer["lectura"]), "refused": refused, "model": response.model}
    # Nothing was changed until here, so a failure leaves the account as it was.
    for company in mine["open"]:
        company["trim"] = True
        if company["symbol"] in leaving:
            company["leaving"] = leaving[company["symbol"]]
    mine["orders"], mine["reviewed"] = orders, today.isoformat()
    mine["shortlist"], mine["new_shortlist"] = options, True
    mine["notes"].append(note)
    return [
        "Revisión de las empresas:",
        *(f"Vende {symbol} al próximo cierre: {reason}" for symbol, reason in leaving.items()),
        *(f"Compra {o['name']} ({o['symbol']}) al próximo cierre. {_plan(o)}" for o in orders),
        *([] if orders or leaving else ["No cambia nada."]),
    ]


def _plan(company: dict[str, Any]) -> str:
    limits = company["limits"]
    return (
        f"{company['reason']} Riesgo: {company['risk']} La vende si sus ventas cambian menos de "
        f"{limits['growth']:+.0%} en un año, si gana menos de {limits['margin']:.0%} de lo que "
        f"vende o si debe más de {limits['debt_years']:.1f} años de su caja."
    )


def closes_for(
    state: engine.State, now: datetime, fetch: Callable[[str], dict[str, Any]]
) -> companies.Part:
    mine = state.companies or {"open": [], "basket": {}}
    names = {engine.STOCKS, *(c["symbol"] for c in mine["open"]), *mine["basket"]}
    since = date.fromisoformat(state.last_day) - timedelta(days=5)
    bars = daily_bars(sorted(names), since, now, fetch)
    return companies.Part({s: {d: b["c"] for d, b in days.items()} for s, days in bars.items()})


def summary(state: engine.State, *, plans: bool = False) -> str:
    mine = state.companies
    if mine is None:
        return ""
    lines = [f"Empresas a largo plazo, desde el {mine['since']} (simuladas)"]
    if mine["stopped"]:
        lines.append("  APAGADA.")
    if mine["started"]:
        lines.append(f"  {companies.comparison(mine)}")
    for c in mine["open"]:
        lines.append(
            f"  {c['name']} ({c['symbol']}): {c['value'] / state.equity:.1%} de la cuenta, "
            f"{c['value'] / c['paid'] - 1:+.1%} desde el {c['day']}"
        )
        if plans:
            lines.append(f"    {_plan(c)}")
    for o in mine["orders"]:
        plan = _plan(o) if plans else o["reason"]
        lines.append(f"  Compra al próximo cierre: {o['name']} ({o['symbol']}). {plan}")
    empty = companies.COUNT - len(mine["open"]) - len(mine["orders"])
    if mine["notes"] and empty > 0:
        lines.append(f"  Lugares libres: {empty} de {companies.COUNT}. Sigue en Acciones.")
        lines += [f"  Quedó afuera {r}." for r in mine["notes"][-1].get("refused", [])]
    lines += [
        f"  Vendida el {c['closed']}: {c['name']}, {c['gain']:+.1%}. {c['why']}"
        for c in mine["closed"][-5:]
    ]
    if not (mine["open"] or mine["orders"] or mine["notes"]):
        lines.append("  Todavía no eligió.")
    if plans and mine["notes"]:
        lines.append(f"  Cómo eligió: {mine['notes'][-1].get('reading', 'no hizo falta')}")
        lines.append("  Pasaron el filtro: " + ", ".join(c["symbol"] for c in mine["shortlist"]))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    # The daily run of the account imports this module.
    from cerebro.__main__ import load, notify, read_env, save  # noqa: PLC0415

    parser = argparse.ArgumentParser(prog="cerebro.chooser")
    parser.add_argument("command", choices=["contacto", "prender", "elegir", "apagar"])
    parser.add_argument("--state", type=Path, default=Path("/var/lib/apex-cerebro/estado.json"))
    parser.add_argument("--env", type=Path, default=Path(".env"), help="claves del bot")
    args = parser.parse_args(argv)
    env = read_env(args.env)
    if args.command == "contacto":
        try:
            if not balances.sec_fetch(contact(env))("/submissions/CIK0000320193.json"):
                raise balances.BalanceError("la SEC no trajo datos")
        except (PlanError, balances.BalanceError) as exc:
            sys.exit(f"ERROR: {exc}")
        print("La SEC responde.")
        return 0
    state = load(args.state)
    if state is None:
        sys.exit("Primero hay que instalar el cerebro.")
    if args.command == "prender":
        if state.companies is None:
            state.companies = companies.new_companies(state)
        state.companies["stopped"] = False
        save(args.state, state)
        print(f"Empresas prendidas: hasta {companies.SHARE:.0%} de la cuenta, simulado.")
        return 0
    if args.command == "apagar":
        if state.companies:
            state.companies["stopped"] = True
            save(args.state, state)
        print("Empresas apagadas. Al próximo cierre vende las que tenga.")
        return 0
    try:
        now = datetime.now(UTC)
        if not is_due(state, now.astimezone(NEW_YORK).date()):
            return 0
        fetch = alpaca_fetch(env.get("ALPACA_API_KEY", ""), env.get("ALPACA_API_SECRET", ""))
        events = choose(
            state,
            connect(env),
            now,
            balances.sec_fetch(contact(env)),
            alpaca_quotes(now, fetch),
            lambda: save(args.state, state),
        )
        save(args.state, state)
    except Exception as exc:
        # The account goes on with what it has. Never stay silent: nobody watches this.
        known = isinstance(exc, (PlanError, engine.PriceError, balances.BalanceError))
        reason = exc if known else type(exc).__name__
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        notify(env, f"Cerebro (simulación): no pudo revisar las empresas: {reason}")
        return 1
    print("\n".join(events))
    notify(env, "Cerebro (simulación): " + "\n".join(events))
    return 0


if __name__ == "__main__":
    sys.exit(main())
