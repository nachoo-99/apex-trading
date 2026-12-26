"""``python -m cerebro.trader clave | prender | pensar | apagar``: a model that proposes trades.

After each close, Claude reads the prices behind the charts of a fixed list of shares
and funds. It answers with trades or with nothing. ``bets.py`` decides what is allowed
and moves the simulated money; the model never touches a trade that is already open.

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

from cerebro import bets, engine
from cerebro.model import PlanError, ask, closed, connect, cost, read_answer, safe
from cerebro.prices import NEW_YORK, alpaca_fetch, daily_bars

if TYPE_CHECKING:
    from collections.abc import Callable

MONTHLY_LIMIT = 10.0  # dollars; past it nobody is asked until next month
HISTORY = timedelta(days=400)
OPENING = (9, 30)
# Fixed before starting. Bitcoin, SPY, IEF and GLD are already in the account.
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
- Antes de entrar fijás "stop" (precio al que se vende perdiendo), "objetivo" (precio al que se \
vende ganando) y "ruedas" (plazo máximo, de {bets.SESSIONS[0]} a {bets.SESSIONS[1]}). Después no \
se pueden cambiar.
- El stop va entre {bets.STOP_RANGE[0]:.0%} y {bets.STOP_RANGE[1]:.0%} por debajo del precio. El \
objetivo tiene que estar por lo menos tan lejos como el stop. Si un día toca los dos, cuenta el \
stop.
- Hasta {bets.NEW_PER_DAY} trades nuevos por día.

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
por campo. "lectura" cuenta qué ves en general y, si no proponés nada, por qué. "motivo" es la \
ventaja que ves y "se_equivoca_si" lo que mostraría que estabas equivocado."""


def schema() -> dict[str, Any]:
    text = {"type": "string"}
    trade = closed(
        {
            "simbolo": {"type": "string", "enum": list(UNIVERSE)},
            "motivo": text,
            "se_equivoca_si": text,
            "stop": {"type": "number"},
            "objetivo": {"type": "number"},
            "ruedas": {"type": "integer"},
        }
    )
    return closed({"lectura": text, "trades": {"type": "array", "items": trade}})


# --- What the model sees ---------------------------------------------------------


def chart(name: str, days: dict[date, dict[str, float]]) -> dict[str, Any]:
    """A year in weekly closes, five weeks day by day, and the usual measures."""
    dates = sorted(days)
    bars = [days[d] for d in dates]
    closes = [b["c"] for b in bars]
    last = closes[-1]
    ranges = [
        max(b["h"], before) - min(b["l"], before)
        for b, before in zip(bars[-14:], closes[-15:-1], strict=True)
    ]
    moves = [b - a for a, b in zip(closes[-15:-1], closes[-14:], strict=True)]
    up, down = sum(m for m in moves if m > 0), -sum(m for m in moves if m < 0)
    volume = statistics.fmean(b["v"] for b in bars[-50:])
    return {
        "nombre": name,
        "precio": _short(last),
        "movimiento_diario": f"{statistics.fmean(ranges) / last:.1%}",
        "rsi_14": round(100 * up / (up + down)) if up + down else 50,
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
    data = {
        "ultimo_cierre": day.isoformat(),
        "lugares_libres": free,
        "abiertos": [
            {"simbolo": t["symbol"], "motivo": t["reason"]}
            for t in trader["open"] + trader["orders"]
        ],
        "mercado": {
            s: chart(UNIVERSE[s], days) for s, days in bars.items() if _complete(days, day)
        },
    }
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return "Decidí si hay trades para mañana con estos datos. El volumen está comparado con su " + (
        "promedio de 50 ruedas.\n\n" + text
    )


def _complete(days: dict[date, Any], day: date) -> bool:
    return day in days and len(days) >= 60


# --- What it is allowed to ask for -------------------------------------------------


def check(
    answer: dict[str, Any], trader: dict[str, Any], bars: dict[str, Any], day: date, free: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """The orders that respect the limits, and why the others were left out."""
    orders: list[dict[str, Any]] = []
    refused = []
    taken = {t["symbol"] for t in trader["open"] + trader["orders"]}
    for given in answer["trades"]:
        symbol = given["simbolo"]
        days = bars.get(symbol, {})
        if symbol not in UNIVERSE or not _complete(days, day):
            refused.append(f"{symbol}: no hay precios completos")
            continue
        price = days[day]["c"]
        order = {
            "symbol": symbol,
            "reason": safe(given["motivo"]),
            "wrong_if": safe(given["se_equivoca_si"]),
            "stop": float(given["stop"]),
            "target": float(given["objetivo"]),
            "max_sessions": int(given["ruedas"]),
            "last": price,
        }
        reason = bets.problem(order, price)
        if symbol in taken:
            reason = "ya está abierto"
        elif not bets.SESSIONS[0] <= order["max_sessions"] <= bets.SESSIONS[1]:
            reason = f"el plazo es de {order['max_sessions']} ruedas"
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
    month = now.strftime("%Y-%m")
    spent = trader["spent"].get(month, 0.0)
    if spent >= MONTHLY_LIMIT:
        raise PlanError(f"ya se gastaron USD {spent:.2f} este mes (tope: {MONTHLY_LIMIT:.0f})")
    day = date.fromisoformat(state.last_day)
    bars = daily_bars(list(UNIVERSE), day - HISTORY, now, fetch)
    newest = max((d for days in bars.values() for d in days), default=None)
    if newest != day:
        raise PlanError(f"la cuenta está al {day} y los precios al {newest}")
    response = ask(client, SYSTEM, schema(), build_prompt(trader, bars, day, free), effort="medium")
    trader["spent"][month] = spent + cost(response)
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
        "reading": safe(answer["lectura"]),
        "orders": [o["symbol"] for o in orders],
        "refused": refused,
    }
    trader["notes"].append(note)
    if not orders:
        return []
    plans = [
        f"{o['symbol']}: {o['reason']} Sale en {o['stop']:,.2f} si pierde o en "
        f"{o['target']:,.2f} si gana, en {o['max_sessions']} ruedas como máximo. "
        f"Se equivoca si: {o['wrong_if']}"
        for o in orders
    ]
    return ["La IA quiere comprar a la próxima apertura:", *plans]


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
    for t in trader["open"]:
        lines.append(
            f"  Abierto: {t['symbol']} desde el {t['day']}, {t['value'] / t['paid'] - 1:+.1%}. "
            f"Sale en {t['stop']:,.2f} o {t['target']:,.2f}. {t['reason']}"
        )
    for t in trader["orders"]:
        lines.append(f"  Compra a la próxima apertura: {t['symbol']}. {t['reason']}")
    for t in closed_trades[-5:]:
        lines.append(
            f"  Cerrado: {t['symbol']}, {t['day']} a {t['closed']}, {t['gain']:+.1%} "
            f"(la lista, {t['list']:+.1%}): {t['why']}"
        )
    if trader["notes"]:
        note = trader["notes"][-1]
        lines.append(f"  Lo que vio el {note['day']}: {note['reading']}")
    return "\n".join(lines)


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
    if events:
        print("\n".join(events))
        notify(env, "Cerebro (simulación): " + "\n".join(events))
    print(f"ok IA hasta {state.last_day}")
    return 0


OFF = "la apagaste"

if __name__ == "__main__":
    sys.exit(main())
