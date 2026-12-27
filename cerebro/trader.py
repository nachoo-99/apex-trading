"""``python -m cerebro.trader clave | prender | pensar | apagar``: a model that proposes trades.

After each close, Claude reads the prices behind the charts of a fixed list of shares
and funds. It answers with trades or with nothing. ``playbook.py`` has the strategies it
may use, and ``bets.py`` the limits and the simulated money. The model never touches a
trade that is already open. Once closed, it reviews it for people to read.

There is no backtest on purpose: the model may know what old prices did next.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cerebro import bets, engine, playbook
from cerebro.model import PlanError, ask, closed, connect, cost, read_answer, safe
from cerebro.prices import NEW_YORK, alpaca_fetch, daily_bars

if TYPE_CHECKING:
    from collections.abc import Callable

MONTHLY_LIMIT = 10.0  # dollars; past it nobody is asked until next month
HISTORY = timedelta(days=400)
OPENING = (9, 30)
# Fixed before starting. Bitcoin, SPY, IEF and GLD are already in the account.
REFERENCES = {"SPY": "bolsa de EE. UU.", "IEF": "bonos del Tesoro", "GLD": "oro", "IBIT": "Bitcoin"}
UNIVERSE = {
    "QQQ": "tecnológicas grandes",
    "IWM": "empresas chicas de EE. UU.",
    "XLE": "energía",
    "XLF": "bancos",
    "XLV": "salud",
    "XLK": "tecnología",
    "XLI": "industria",
    "XLU": "servicios públicos",
    "SMH": "semiconductores",
    "EEM": "países emergentes",
    "EWZ": "Brasil",
    "FXI": "China",
    "EWJ": "Japón",
    "INDA": "India",
    "ARGT": "Argentina",
    "SLV": "plata",
    "USO": "petróleo",
    "URA": "uranio",
    "TLT": "bonos largos del Tesoro",
    "HYG": "bonos de empresas riesgosas",
    "ETHA": "Ethereum",
    "AAPL": "Apple",
    "MSFT": "Microsoft",
    "NVDA": "Nvidia",
    "AMZN": "Amazon",
    "GOOGL": "Google",
    "META": "Meta",
    "TSLA": "Tesla",
    "JPM": "JPMorgan",
    "XOM": "Exxon",
    "MELI": "Mercado Libre",
    "YPF": "YPF",
    "GGAL": "Grupo Galicia",
    "COIN": "Coinbase",
    "KO": "Coca-Cola",
    "LLY": "Eli Lilly",
}

SYSTEM = f"""\
Sos quien hace los trades de una cuenta simulada. Mirás los precios de una lista de acciones y \
fondos, los mismos datos que dibujan un gráfico, y decidís si hay algo para comprar mañana.

Cómo funciona:
- Solo se compra, a la apertura siguiente. No hay ventas en corto ni plata prestada.
- Cada trade usa {bets.SIZE:.1%} de la cuenta. Comprar y vender cuesta cerca de 0,2% en total.
- Antes de entrar fijás el "stop", el precio al que se vende perdiendo: entre \
{bets.STOP_RANGE[0]:.0%} y {bets.STOP_RANGE[1]:.0%} por debajo del precio. Después no se cambia.
- En las estrategias de tendencia no hay objetivo: la salida sube sola detrás del cierre más alto, \
a {playbook.TRAIL_RANGES} movimientos diarios (o a la distancia del stop, si es mayor), hasta \
{playbook.TREND_SESSIONS} ruedas. La idea es perder poco cuando falla y dejar correr lo que \
funciona. Ahí "objetivo" y "ruedas" van en null.
- En las otras fijás "objetivo" (precio al que se vende ganando) y "ruedas" (plazo máximo). Si un \
día toca el stop y el objetivo, cuenta el stop.
- Hasta {bets.NEW_PER_DAY} trades nuevos por día.

Primero mirá el mercado entero ("panorama") y después cada nombre. Solo podés usar estas \
estrategias, y el código rechaza el trade que no cumple la suya:
{playbook.manual()}

"resultados" dice cómo le fue a cada una en esta cuenta, contra la lista. Con pocos trades es casi \
todo suerte: no la descartes ni la prefieras por dos o tres. En las de tendencia es normal errar \
más veces de las que se acierta, si lo que se gana al acertar es bastante más grande.

Te miden así: cada trade contra haber tenido toda la lista en partes iguales esos mismos días, ya \
descontados los costos. Subir junto con el mercado no suma.

Cómo decidir:
- No proponer nada es la respuesta correcta muchos días. Proponé solo si podés explicar qué \
ventaja ves y por qué todavía no está en el precio.
- Tené en cuenta cuánto se mueve cada cosa por día ("movimiento_diario"): un stop más cerca que \
el ruido normal se toca solo.
- No repitas la misma apuesta con dos nombres, ni una que ya esté abierta.
- Usá solo los datos que recibís. No uses lo que recuerdes de esas fechas ni inventes noticias.

Escribí en español rioplatense, claro, para alguien que no es especialista, una o dos oraciones \
por campo. "mercado" dice cómo está el mercado y qué estrategias le van. "lectura" cuenta qué \
ves en los nombres y, si no proponés nada, por qué. "motivo" es la \
ventaja que ves y "se_equivoca_si" lo que mostraría que estabas equivocado."""


def schema() -> dict[str, Any]:
    text = {"type": "string"}
    empty = {"type": "null"}
    trade = closed(
        {
            "simbolo": {"type": "string", "enum": list(UNIVERSE)},
            "estrategia": {"type": "string", "enum": list(playbook.STRATEGIES)},
            "motivo": text,
            "se_equivoca_si": text,
            "stop": {"type": "number"},
            "objetivo": {"anyOf": [{"type": "number"}, empty]},
            "ruedas": {"anyOf": [{"type": "integer"}, empty]},
        }
    )
    return closed({"mercado": text, "lectura": text, "trades": {"type": "array", "items": trade}})


# --- What the model sees ---------------------------------------------------------


def chart(name: str, days: dict[date, dict[str, float]]) -> dict[str, Any]:
    """A year in weekly closes, five weeks day by day, and the usual measures."""
    dates = sorted(days)
    bars = [days[d] for d in dates]
    closes = [b["c"] for b in bars]
    last = closes[-1]
    volume = statistics.fmean(b["v"] for b in bars[-50:])
    return {
        "nombre": name,
        "precio": _short(last),
        "movimiento_diario": f"{playbook.daily_range(bars):.1%}",
        "rsi_14": round(playbook.rsi(closes)),
        "contra_promedio": {
            str(n): f"{last / statistics.fmean(closes[-n:]) - 1:+.1%}"
            for n in (20, 50, 200)
            if len(closes) >= n
        },
        "maximo_del_año": _short(max(b["h"] for b in bars[-252:])),
        "minimo_del_año": _short(min(b["l"] for b in bars[-252:])),
        "cierres_semanales": [_short(c) for c in closes[-252::5]],
        "dias_apertura_max_min_cierre_volumen": [
            [d.strftime("%m-%d"), *(_short(b[k]) for k in "ohlc"), round(b["v"] / volume, 1)]
            for d, b in zip(dates[-25:], bars[-25:], strict=True)
        ],
    }


def _short(price: float) -> float:
    return float(f"{price:.5g}")


def build_prompt(trader: dict[str, Any], bars: dict[str, Any], day: date, free: int) -> str:
    whole = {s: days for s, days in bars.items() if complete(days, day)}
    found = playbook.measures(whole, [s for s in whole if s in UNIVERSE])
    results = playbook.results(trader)
    data = {
        "ultimo_cierre": day.isoformat(),
        "lugares_libres": free,
        "abiertos": [
            {"simbolo": t["symbol"], "estrategia": t.get("strategy"), "motivo": t["reason"]}
            for t in trader["open"] + trader["orders"]
        ],
        "panorama": playbook.overview(found, playbook.paused(trader)),
        "resultados": {
            name: {
                "cerrados": r["count"],
                "ganados": r["won"],
                "promedio_al_acertar": f"{r['when_right']:+.1%}",
                "promedio_al_errar": f"{r['when_wrong']:+.1%}",
                "contra_la_lista_por_trade": f"{r['extra']:+.1%}",
                "en_pausa": r["paused"],
            }
            for name, r in results.items()
        },
        "lista": {s: chart(UNIVERSE[s], days) for s, days in whole.items() if s in UNIVERSE},
    }
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return "Decidí si hay trades para mañana con estos datos. El volumen está comparado con su " + (
        "promedio de 50 ruedas.\n\n" + text
    )


def complete(days: dict[date, Any], day: date) -> bool:
    return day in days and len(days) >= 60


# --- What it is allowed to ask for -------------------------------------------------


def check(
    answer: dict[str, Any], trader: dict[str, Any], bars: dict[str, Any], day: date, free: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """The orders that respect the limits, and why the others were left out."""
    orders: list[dict[str, Any]] = []
    refused = []
    taken = {t["symbol"] for t in trader["open"] + trader["orders"]}
    whole = {s: days for s, days in bars.items() if complete(days, day)}
    found = playbook.measures(whole, [s for s in whole if s in UNIVERSE])
    state, resting = playbook.market(found), playbook.paused(trader)
    for given in answer["trades"]:
        symbol = given["simbolo"]
        if symbol not in UNIVERSE or symbol not in whole:
            refused.append(f"{symbol}: no hay precios completos")
            continue
        price = whole[symbol][day]["c"]
        order = {
            "symbol": symbol,
            "strategy": given["estrategia"],
            "market": state,
            "rules": bets.VERSION,
            "reason": safe(given["motivo"]),
            "wrong_if": safe(given["se_equivoca_si"]),
            "stop": float(given["stop"]),
            "target": given["objetivo"],
            "max_sessions": given["ruedas"],
            "last": price,
        }
        reason = playbook.objection(order, found[symbol], state, resting)
        if reason is None:
            order |= playbook.exits(order, found[symbol])
            reason = bets.problem(order, price)
        if symbol in taken:
            reason = "ya está abierto"
        elif not order["reason"]:
            reason = "no dice el motivo"
        elif len(orders) >= min(free, bets.NEW_PER_DAY):
            reason = "ya no hay lugar"
        if reason:
            refused.append(f"{symbol}: {reason}")
            continue
        taken.add(symbol)
        orders.append(order)
    return orders, refused


def first_day(now: datetime) -> date:
    """First day that opens after the orders were written."""
    local = now.astimezone(NEW_YORK)
    return local.date() + timedelta(days=(local.hour, local.minute) >= OPENING)


# --- Daily run -------------------------------------------------------------------


def recent_bars(
    state: engine.State, now: datetime, fetch: Callable[[str], dict[str, Any]]
) -> dict[str, Any]:
    since = date.fromisoformat(state.last_day) - timedelta(days=5)
    return daily_bars(list(UNIVERSE), since, now, fetch)


def trades_with(bars: dict[str, Any]) -> Callable[[engine.State, date, date], list[str]]:
    plain: bets.Bars = {
        s: {d: (b["o"], b["h"], b["l"], b["c"]) for d, b in days.items()}
        for s, days in bars.items()
    }
    return lambda state, previous, day: bets.session(state, previous, day, plain)


def think(
    state: engine.State,
    client: Any,
    now: datetime,
    fetch: Callable[[str], dict[str, Any]],
    save: Callable[[], None],
) -> list[str]:
    """Ask once per close and leave the orders written in the account."""
    trader = state.trader
    if trader is None or trader["stopped"] or state.braked:
        return []
    free = bets.MAX_OPEN - len(trader["open"]) - len(trader["orders"])
    if trader["decided"] == state.last_day or free <= 0:
        return []
    check_budget(state, now)
    day = date.fromisoformat(state.last_day)
    bars = daily_bars([*UNIVERSE, *REFERENCES], day - HISTORY, now, fetch)
    newest = max((d for days in bars.values() for d in days), default=None)
    if newest != day:
        raise PlanError(f"la cuenta está al {day} y los precios al {newest}")
    if not complete(bars[playbook.STOCKS], day):
        raise PlanError(f"faltan precios de {playbook.STOCKS}")
    response = ask(client, SYSTEM, schema(), build_prompt(trader, bars, day, free), effort="medium")
    pay(trader, now, response)
    save()  # it was spent even if the answer is rejected below
    answer = read_answer(response)
    orders, refused = check(answer, trader, bars, day, free)
    start = first_day(now).isoformat()
    trader["orders"] += [order | {"from": start} for order in orders]
    trader["decided"] = state.last_day
    note = {
        "day": state.last_day,
        "written": now.isoformat(),
        "model": response.model,
        "market": safe(answer["mercado"]),
        "reading": safe(answer["lectura"]),
        "orders": [o["symbol"] for o in orders],
        "refused": refused,
    }
    trader["notes"].append(note)
    if not orders:
        return []
    plans = [
        f"{o['symbol']} ({o['strategy']}): {o['reason']} {bets.exit_plan(o)} "
        f"Se equivoca si: {o['wrong_if']}"
        for o in orders
    ]
    return ["La IA quiere comprar a la próxima apertura:", *plans]


def check_budget(state: engine.State, now: datetime) -> None:
    """One limit for everything the account asks."""
    month = now.strftime("%Y-%m")
    parts = (state.trader, state.companies)
    spent = sum(part["spent"].get(month, 0.0) for part in parts if part)
    if spent >= MONTHLY_LIMIT:
        raise PlanError(f"ya se gastaron USD {spent:.2f} este mes (tope: {MONTHLY_LIMIT:.0f})")


def pay(part: dict[str, Any], now: datetime, response: Any) -> None:
    month = now.strftime("%Y-%m")
    part["spent"][month] = part["spent"].get(month, 0.0) + cost(response)


# --- Review of closed trades ------------------------------------------------------

CAUSES = [
    "la idea funcionó",
    "ganó por otra cosa",
    "la idea falló",
    "la idea era razonable y no se dio",
]
REVIEW = """\
Revisás trades simulados que ya cerraron. Cada uno trae la estrategia, lo que se escribió antes de \
entrar, los precios desde diez ruedas antes hasta la salida y cuánto dio la lista entera en esos \
días. Decí con franqueza qué pasó, sin adivinar noticias: usá solo estos datos. "causa" es la que \
mejor lo describe. "leccion" es una o dos oraciones en español rioplatense, claras para alguien \
que no es especialista: qué se vio en los precios y qué convendría mirar la próxima vez. Si fue \
suerte, buena o mala, decilo. Devolvé una revisión por trade, con su mismo "numero"."""


def review(
    state: engine.State,
    client: Any,
    now: datetime,
    fetch: Callable[[str], dict[str, Any]],
    save: Callable[[], None],
) -> list[str]:
    """Write down what each closed trade taught. It is for people and the review at 100
    trades: the model that decides never reads it, because one trade is mostly luck."""
    trader = state.trader
    pending = [t for t in bets.of_this_version(trader) if "lesson" not in t] if trader else []
    if trader is None or not pending:
        return []
    check_budget(state, now)
    since = date.fromisoformat(min(t["day"] for t in pending)) - timedelta(days=20)
    bars = daily_bars(sorted({t["symbol"] for t in pending}), since, now, fetch)
    told = [_told(i, t, bars[t["symbol"]]) for i, t in enumerate(pending)]
    text = {"type": "string"}
    item = closed(
        {"numero": {"type": "integer"}, "causa": text | {"enum": CAUSES}, "leccion": text}
    )
    answers = closed({"revisiones": {"type": "array", "items": item}})
    prompt = json.dumps(told, ensure_ascii=False, separators=(",", ":"))
    response = ask(client, REVIEW, answers, prompt, effort="low")
    pay(trader, now, response)
    save()
    given = {r["numero"]: r for r in read_answer(response)["revisiones"]}
    events = []
    for i, trade in enumerate(pending):
        if i in given:
            trade["cause"], trade["lesson"] = given[i]["causa"], safe(given[i]["leccion"])
            events.append(
                f"Revisión de {trade['symbol']} ({trade['strategy']}, {trade['gain']:+.1%}): "
                f"{trade['cause']}. {trade['lesson']}"
            )
    return events


def _told(number: int, trade: dict[str, Any], days: dict[date, dict[str, float]]) -> dict[str, Any]:
    first, last = date.fromisoformat(trade["day"]), date.fromisoformat(trade["closed"])
    before = [d for d in sorted(days) if d < first][-10:]
    during = [d for d in sorted(days) if first <= d <= last]
    return {
        "numero": number,
        "simbolo": trade["symbol"],
        "estrategia": f"{trade['strategy']}: {playbook.STRATEGIES[trade['strategy']].when}",
        "mercado_al_entrar": trade["market"],
        "motivo": trade["reason"],
        "se_equivoca_si": trade["wrong_if"],
        "entrada": [trade["day"], _short(trade["entry"])],
        "stop_inicial": _short(trade["first_stop"]),
        "salida": [trade["closed"], _short(trade["price"]), trade["why"]],
        "resultado": f"{trade['gain']:+.1%}",
        "la_lista_en_esos_dias": f"{trade['list']:+.1%}",
        "dias_apertura_max_min_cierre": [
            [d.strftime("%m-%d"), *(_short(days[d][k]) for k in "ohlc")] for d in before + during
        ],
    }


def lessons(trader: dict[str, Any]) -> str:
    """Every review, for people."""
    reviewed = [t for t in trader["closed"] if t.get("lesson")]
    if not reviewed:
        return "Todavía no hay trades de la IA revisados."
    return "\n".join(
        [
            "Lo que dejó cada trade de la IA:",
            *(
                f"  {t['closed']} {t['symbol']} ({t['strategy']}), {t['gain']:+.1%}: "
                f"{t['cause']}. {t['lesson']}"
                for t in reviewed
            ),
        ]
    )


def summary(trader: dict[str, Any]) -> str:
    spent = sum(trader["spent"].values())
    closed_trades = trader["closed"]
    lines = [
        f"Trades de la IA desde el {trader['since']} (simulados)",
        f"  Resultado: USD {bets.result(trader):+,.2f}. Gastado en el modelo: USD {spent:.2f}",
        f"  {bets.verdict(trader)}",
    ]
    if trader["stopped"]:
        lines.append(f"  APAGADA: {trader['stopped']}.")
    for name, r in playbook.results(trader).items():
        if r["count"]:
            lines.append(
                f"  Estrategia {name}: {r['won']} ganados de {r['count']}. Al acertar "
                f"{r['when_right']:+.1%}, al errar {r['when_wrong']:+.1%}. Contra la lista "
                f"{r['extra']:+.1%} por trade. USD {r['dollars']:+,.2f}"
                + (". EN PAUSA" if r["paused"] else "")
            )
    for t in trader["open"]:
        lines.append(
            f"  Abierto: {t['symbol']}{_named(t)} desde el {t['day']}, "
            f"{t['value'] / t['paid'] - 1:+.1%}. {bets.exit_plan(t)} {t['reason']}"
        )
    for t in trader["orders"]:
        lines.append(
            f"  Compra a la próxima apertura: {t['symbol']}{_named(t)}. "
            f"{bets.exit_plan(t)} {t['reason']}"
        )
    for t in closed_trades[-5:]:
        lines.append(
            f"  Cerrado: {t['symbol']}{_named(t)}, {t['day']} a {t['closed']}, {t['gain']:+.1%} "
            f"(la lista, {t['list']:+.1%}): {t['why']}"
        )
    if trader["notes"]:
        note = trader["notes"][-1]
        seen = " ".join(filter(None, [note.get("market"), note["reading"]]))
        lines.append(f"  Lo que vio el {note['day']}: {seen}")
    return "\n".join(lines)


def _named(trade: dict[str, Any]) -> str:
    """Trades from before the strategies have none."""
    return f" ({trade['strategy']})" if trade.get("strategy") else ""


def look_back(
    state: engine.State,
    client: Any,
    fetch: Callable[[str], dict[str, Any]],
    save: Callable[[], None],
) -> list[str]:
    """On closed trades. What fails is tried again next time: the new ones are already saved."""
    from cerebro import rule  # noqa: PLC0415  # it imports this module

    events: list[str] = []
    try:
        events = review(state, client, datetime.now(UTC), fetch, save)
        save()
    except Exception as exc:
        print(f"ERROR al revisar trades cerrados: {type(exc).__name__}", file=sys.stderr)
    try:
        rule.compare(state, datetime.now(UTC), fetch)
        save()
    except Exception as exc:
        print(f"ERROR al comparar con el manual: {type(exc).__name__}", file=sys.stderr)
    return events


def main(argv: list[str] | None = None) -> int:
    # The daily run of the account imports this module.
    from cerebro.__main__ import load, notify, read_env, save  # noqa: PLC0415

    parser = argparse.ArgumentParser(prog="cerebro.trader")
    parser.add_argument("command", choices=["clave", "prender", "pensar", "apagar"])
    parser.add_argument("--state", type=Path, default=Path("/var/lib/apex-cerebro/estado.json"))
    parser.add_argument("--env", type=Path, default=Path(".env"), help="claves del bot")
    args = parser.parse_args(argv)
    env = read_env(args.env)
    if args.command == "clave":
        connect(env, check=True)
        return 0
    state = load(args.state)
    if state is None:
        sys.exit("Primero hay que instalar el cerebro.")
    if args.command == "prender":
        if state.trader is None:
            state.trader = bets.new_trader(state)
        elif state.trader["stopped"] == OFF:
            state.trader["stopped"] = None
        elif state.trader["stopped"]:
            sys.exit(f"No se vuelve a prender: {state.trader['stopped']}.")
        save(args.state, state)
        print(f"IA prendida: hasta {engine.TRADER_SHARE:.0%} de la cuenta, simulado.")
        return 0
    if args.command == "apagar":
        if state.trader and not state.trader["stopped"]:
            state.trader["stopped"] = OFF
            save(args.state, state)
        print("IA apagada. A la próxima apertura cierra lo que tenga.")
        return 0
    if state.trader is None:
        return 0
    try:
        fetch = alpaca_fetch(env.get("ALPACA_API_KEY", ""), env.get("ALPACA_API_SECRET", ""))
        client = connect(env)
        events = think(state, client, datetime.now(UTC), fetch, lambda: save(args.state, state))
        save(args.state, state)
    except Exception as exc:
        # The account goes on without new trades. Never stay silent: nobody watches this.
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        # Outside our own errors, only the type: the text can be anything.
        known = isinstance(exc, (PlanError, engine.PriceError))
        reason = exc if known else type(exc).__name__
        notify(env, f"Cerebro (simulación): hoy la IA no propuso trades: {reason}")
        return 1
    events += look_back(state, client, fetch, lambda: save(args.state, state))
    if events:
        print("\n".join(events))
        notify(env, "Cerebro (simulación): " + "\n".join(events))
    print(f"ok IA hasta {state.last_day}")
    return 0


OFF = "la apagaste"

if __name__ == "__main__":
    sys.exit(main())
