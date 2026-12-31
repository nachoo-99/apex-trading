"""``python3 -m cerebro correr | practica | operar | estado | detalle | rearmar | riesgo | aporte``.

Only the standard library is used.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cerebro import chooser, engine, practice, rule, trader
from cerebro.prices import alpaca_fetch, daily_closes

INITIAL_AMOUNT = 10_000.0
HOME = ZoneInfo("America/Argentina/Buenos_Aires")
COMMANDS = ["correr", "practica", "operar", "estado", "detalle", "rearmar", "riesgo", "aporte"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cerebro", description="Reglas diarias, sin plata real.")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("value", nargs="?", help="el nivel de riesgo o los dólares del aporte")
    parser.add_argument("who", nargs="?", help="quién pone el aporte")
    parser.add_argument("--state", type=Path, default=Path("/var/lib/apex-cerebro/estado.json"))
    parser.add_argument("--env", type=Path, default=Path(".env"), help="claves del bot")
    args = parser.parse_args(argv)
    if args.command == "correr":
        return run(args.state, read_env(args.env))
    practice_path = args.state.with_name("practica.json")
    if args.command == "practica":
        return check_practice(read_env(args.env))
    if args.command == "operar":
        return operate(practice_path, read_env(args.env))
    practiced = load(practice_path)
    state = load(args.state)
    if state is None:
        sys.exit("Todavía no arrancó.")
    accounts = {args.state: state, practice_path: practiced}
    changes = {
        "riesgo": lambda: change_level(args.value, accounts),
        "aporte": lambda: deposit(args.value, args.who, state, args.state),
        "rearmar": lambda: rearm(accounts),
    }
    if args.command in changes:
        return changes[args.command]()
    print(summary(state))
    if args.command == "detalle":
        print(detail(state))
    if state.trader:
        print()
        print(trader.summary(state.trader) + rule.summary(state.trader))
        if args.command == "detalle":
            print(trader.lessons(state.trader))
    if state.companies:
        print()
        print(chooser.summary(state, plans=args.command == "detalle"))
    if practiced:
        print()
        print(practice_summary(practiced, state))
    return 0


def rearm(accounts: dict[Path, engine.State | None]) -> int:
    braked = [(path, account) for path, account in accounts.items() if account and account.braked]
    if not braked:
        sys.exit("El freno no está activado: no hay nada para rearmar.")
    for path, account in braked:
        engine.rearm(account)
        save(path, account)
        print("Freno rearmado. Al próximo cierre vuelve a invertir.")
        limit, equity = engine.BRAKE_DRAWDOWN, account.equity
        print(f"El {limit:.0%} se cuenta de nuevo desde USD {equity:,.2f}.")
    return 0


def change_level(level: str | None, accounts: dict[Path, engine.State | None]) -> int:
    known = {path: account for path, account in accounts.items() if account}
    if level not in engine.LEVELS:
        now = next(iter(known.values())).level
        sys.exit(f"Nivel actual: {now}. Se puede elegir: {', '.join(engine.LEVELS)}.")
    for path, account in known.items():
        engine.set_level(account, level)
        save(path, account)
    print(f"Nivel de riesgo: {level}. Se acomoda al próximo cierre.")
    return 0


def deposit(value: str | None, who: str | None, state: engine.State, path: Path) -> int:
    """Write down simulated money that enters at the first close after today."""
    if value == "cancelar":
        if not state.coming:
            sys.exit("No hay aportes esperando.")
        gone = state.coming.pop()
        save(path, state)
        print(f"Cancelado el aporte de USD {gone['amount']:,.2f}.")
        return 0
    # Without thousands separators: 1.500 could be read as one and a half.
    if not re.fullmatch(r"[0-9]+([.,][0-9]{1,2})?", value or ""):
        sys.exit("Escribí los dólares sin separar los miles, por ejemplo: aporte 200 ana")
    who = (who or "").lower()
    if not re.fullmatch(r"[^\W\d_]{1,20}", who) or who in ("inicio", "cancelar"):
        sys.exit("Falta quién lo pone, en una palabra, por ejemplo: aporte 200 ana")
    amount = float(str(value).replace(",", "."))
    if not 0 < amount <= state.equity:
        sys.exit("El aporte tiene que ser mayor que cero y no más que lo que hay en la cuenta.")
    today = datetime.now(HOME).date().isoformat()
    state.coming.append({"day": today, "amount": amount, "who": who})
    save(path, state)
    print(f"Anotado: USD {amount:,.2f} simulados de {who}. Entran al primer cierre después de hoy.")
    print("Si te equivocaste: sudo bash scripts/cerebro.sh aporte cancelar")
    return 0


def run(path: Path, env: dict[str, str]) -> int:
    try:
        state = load(path)
        fetch = alpaca_fetch(env.get("ALPACA_API_KEY", ""), env.get("ALPACA_API_SECRET", ""))
        since = date.fromisoformat(state.last_day) if state else None
        closes = daily_closes(since, datetime.now(UTC), fetch)
        if state is None:
            state = engine.new_state(max(closes), INITIAL_AMOUNT)
            plan = engine.describe(engine.target_weights(closes, max(closes)))
            events = [f"arranca con USD {INITIAL_AMOUNT:,.0f} simulados. Al próximo cierre: {plan}"]
        else:
            trades = companies = None
            if state.trader:
                trades = trader.trades_with(trader.recent_bars(state, datetime.now(UTC), fetch))
            if state.companies:
                companies = chooser.closes_for(state, datetime.now(UTC), fetch)
            events = engine.advance(state, closes, trades=trades, companies=companies)
        save(path, state)
    except Exception as exc:
        # Whatever failed, the saved state is the last good one and the next
        # run picks up from there. Never stay silent: nobody watches this.
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        notify(env, f"Cerebro (simulación): no pudo correr: {exc}")
        return 1
    for event in events:
        print(event)
    if events:
        notify(env, "Cerebro (simulación): " + "\n".join(events))
    print(f"ok hasta {state.last_day}: USD {state.equity:,.2f}")
    return 0


def practice_broker(env: dict[str, str]) -> practice.Practice:
    if env.get("ALPACA_PAPER", "true").lower() != "true":
        raise practice.BrokerError("ALPACA_PAPER no es true, y esto solo opera en práctica")
    keys = env.get("ALPACA_API_KEY", ""), env.get("ALPACA_API_SECRET", "")
    return practice.Practice(practice.paper_send(*keys))


def check_practice(env: dict[str, str]) -> int:
    """Whether the paper account can be used, without sending anything."""
    try:
        broker = practice_broker(env)
        account, missing = broker.account(), broker.not_available()
    except practice.BrokerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if missing:
        print(f"ERROR: Alpaca no vende por fracciones: {', '.join(missing)}", file=sys.stderr)
        return 1
    total = account.cash + sum(account.values.values())
    print(f"Cuenta de práctica de Alpaca lista: USD {total:,.2f} ficticios.")
    return 0


def operate(path: Path, env: dict[str, str]) -> int:
    """Trade in Alpaca's paper account, if it is time. Cron calls it every ten minutes."""
    try:
        broker = practice_broker(env)
        day = broker.session_to_trade()
        state = load(path)
        if day is None or (state and state.last_day >= day.isoformat()):
            return 0
        previous = broker.previous_session(day)
        if state is None:
            state = practice.start(previous, broker.account())
            simulated = load(path.with_name("estado.json"))
            state.level = simulated.level if simulated else engine.NORMAL
        fetch = alpaca_fetch(env["ALPACA_API_KEY"], env["ALPACA_API_SECRET"])
        closes = daily_closes(previous, datetime.now(UTC), fetch)
        events = practice.operate(broker, state, closes, previous, day)
        save(path, state)
    except Exception as exc:
        # Nothing was saved, so the next call goes on from what Alpaca has.
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        notify(env, f"Cerebro (práctica en Alpaca): no pudo operar: {exc}")
        return 1
    for event in events:
        print(event)
    if events:
        notify(env, "Cerebro (práctica en Alpaca): " + "\n".join(events))
    print(f"ok práctica {state.last_day}: USD {state.equity:,.2f}")
    return 0


NAMES = {
    "SPY": "Acciones",
    "IEF": "Bonos",
    "GLD": "Oro",
    engine.CRYPTO: "Bitcoin",
    engine.CASH: "Efectivo",
}


def practice_summary(state: engine.State, simulated: engine.State) -> str:
    """The paper account, and how far it is from the simulation over the same days."""
    lines = [f"Cuenta de práctica de Alpaca, al operar el {state.last_day} (sin plata real)"]
    lines.append(f"  Cuenta:            USD {state.equity:,.2f}")
    lines += [f"  {NAMES[s]:<9} {value / state.equity:>5.1%}" for s, value in state.values.items()]
    if state.braked:
        lines.append("  FRENO ACTIVADO: no compra hasta que lo rearmes.")
    own = {d["day"]: d["equity"] for d in state.days}
    # Without the deposits, which only the simulation has.
    other = {d["day"]: d["equity"] / d.get("units", 1.0) for d in simulated.days}
    shared = sorted(own.keys() & other.keys())
    if len(shared) > 1:
        first, last = shared[0], shared[-1]
        lines.append(
            f"  Del {first} al {last}: práctica {own[last] / own[first] - 1:+.2%}, "
            f"simulación {other[last] / other[first] - 1:+.2%}"
        )
        if simulated.trader or simulated.companies:
            lines.append("  La simulación incluye la IA y las empresas. La práctica, no.")
    return "\n".join([*lines, *last_trades(state)])


def last_trades(state: engine.State) -> list[str]:
    lines = ["Últimas operaciones:"] if state.trades else []
    for t in state.trades[-6:]:
        action = "compra" if t["amount"] > 0 else "venta"
        price = f" a {t['price']:,.2f}" if "price" in t else ""
        part, amount = NAMES[t["symbol"]], abs(t["amount"])
        lines.append(f"  {t['day']} {action} {part} USD {amount:,.2f}{price}")
    return lines


def money(state: engine.State) -> list[str]:
    """What is there. With deposits, what was put in goes apart from what was won."""
    equity, stocks = state.equity, state.benchmark
    if not state.deposits:
        return [
            f"  Cuenta:            USD {equity:,.2f} ({equity / state.initial - 1:+.1%})",
            f"  Todo en la bolsa:  USD {stocks:,.2f} ({stocks / state.initial - 1:+.1%})",
        ]
    own = equity / state.units / state.initial - 1
    return [
        f"  Cuenta:            USD {equity:,.2f}",
        f"  Puesto:            USD {state.put_in:,.2f}",
        f"  Ganado:            USD {equity - state.put_in:+,.2f}. Rendimiento sin contar los "
        f"aportes: {own:+.1%}",
        f"  Todo en la bolsa, con los mismos aportes: USD {stocks:,.2f} "
        f"(ganado: USD {stocks - state.put_in:+,.2f})",
        *(
            f"  De {who}: puso USD {amount:,.2f}, hoy vale USD {worth:,.2f}"
            for who, (amount, worth) in engine.parts(state).items()
        ),
    ]


def summary(state: engine.State) -> str:
    equity = state.equity
    lines = [
        f"Simulación al {state.last_day} (sin plata real)",
        *money(state),
        f"  Caída desde el máximo: {state.drawdown:.1%} "
        f"(achica desde cerca de 12%, límite {engine.BRAKE_DRAWDOWN:.0%})",
        f"  Nivel de riesgo: {state.level}"
        + (f", desde el {state.level_changes[-1]['day']}" if state.level_changes else ""),
        *(f"  {NAMES[s]:<9} {value / equity:>5.1%}" for s, value in state.values.items()),
    ]
    if state.trader:
        lines.append(f"  {'Trades IA':<9} {state.in_trades / equity:>5.1%}")
    if state.companies:
        lines.append(f"  {'Empresas':<9} {state.in_companies / equity:>5.1%}")
    lines += [f"  Aporte en camino:  USD {d['amount']:,.2f} de {d['who']}" for d in state.coming]
    if state.braked:
        lines.append("  FRENO ACTIVADO: no compra hasta que lo rearmes.")
    elif state.rebalance_next:
        lines.append("  Compra al próximo cierre.")
    return "\n".join([*lines, *last_trades(state)])


def detail(state: engine.State) -> str:
    """What each rule wants. They share one account, so none has a result of its own."""
    lines = ["Qué pide cada regla, con toda la cuenta:"]
    for name, share in engine.SHARES.items():
        wanted = state.asked.get(name)
        said = engine.describe(wanted) if wanted else "todavía nada"
        lines.append(f"  {name} (pesa {share:.0%}): {said}")
    held = engine.insurance(state.drawdown) if not state.braked else 0.0
    lines.append(f"  Por el seguro de caída, la cuenta sigue el {held:.0%} de eso.")
    return "\n".join(lines)


def load(path: Path) -> engine.State | None:
    if not path.exists():
        return None
    return engine.State.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save(path: Path, state: engine.State) -> None:
    write_json(path, state.to_dict())


def write_json(path: Path, data: dict[str, Any]) -> None:
    """All or nothing: a crash halfway leaves the previous file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    with partial.open("w", encoding="utf-8") as text:
        json.dump(data, text, indent=1)
        text.flush()
        os.fsync(text.fileno())
    partial.replace(path)


def read_env(path: Path) -> dict[str, str]:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and not key.lstrip().startswith("#"):
            env[key.strip()] = value.strip()
    return env


def notify(env: dict[str, str], text: str) -> None:
    token, chat = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
    if not (token and chat):
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text})
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        with urllib.request.urlopen(url, data=data.encode(), timeout=20):
            pass
    except Exception as exc:
        # Only the type: the message can carry the URL, which has the token.
        print(f"no pude avisar por Telegram: {type(exc).__name__}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
