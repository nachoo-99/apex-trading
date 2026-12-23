"""``python3 -m cerebro correr | estado | rearmar``. Only the standard library is used."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cerebro import engine, trend
from cerebro.prices import alpaca_fetch, daily_closes

if TYPE_CHECKING:
    from types import ModuleType

INITIAL_AMOUNT = 10_000.0
RULES: dict[str, ModuleType] = {"cerebro": engine, "tendencia": trend}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cerebro", description="Reglas diarias, en simulación.")
    parser.add_argument("command", choices=["correr", "estado", "rearmar"])
    parser.add_argument("--rules", choices=list(RULES), default="cerebro")
    parser.add_argument("--versus", type=Path, help="otra simulación, para comparar en estado")
    parser.add_argument("--state", type=Path, default=Path("/var/lib/apex-cerebro/estado.json"))
    parser.add_argument("--env", type=Path, default=Path(".env"), help="claves del bot")
    args = parser.parse_args(argv)
    rules = RULES[args.rules]
    if args.command == "correr":
        return run(args.state, read_env(args.env), rules)
    state = load(args.state)
    if state is None:
        sys.exit("Todavía no arrancó.")
    if args.command == "rearmar":
        if not state.braked:
            sys.exit("El freno no está activado: no hay nada para rearmar.")
        engine.rearm(state)
        save(args.state, state)
        print("Freno rearmado. Al próximo cierre vuelve a invertir.")
        print(f"El {rules.BRAKE_DRAWDOWN:.0%} se cuenta de nuevo desde USD {state.equity:,.2f}.")
        return 0
    print(summary(state, rules, load(args.versus) if args.versus else None))
    return 0


def run(path: Path, env: dict[str, str], rules: ModuleType = engine) -> int:
    try:
        state = load(path)
        fetch = alpaca_fetch(env.get("ALPACA_API_KEY", ""), env.get("ALPACA_API_SECRET", ""))
        since = date.fromisoformat(state.last_day) if state else None
        closes = daily_closes(since, datetime.now(UTC), fetch)
        if state is None:
            state = engine.new_state(max(closes), INITIAL_AMOUNT)
            plan = engine.describe(rules.target_weights(closes, max(closes)))
            events = [f"arranca con USD {INITIAL_AMOUNT:,.0f} simulados. Al próximo cierre: {plan}"]
        else:
            events = rules.advance(state, closes)
        save(path, state)
    except Exception as exc:
        # Whatever failed, the saved state is the last good one and the next
        # run picks up from there. Never stay silent: nobody watches this.
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        notify(env, f"{rules.NAME} (simulación): no pudo correr: {exc}")
        return 1
    for event in events:
        print(event)
    if events:
        notify(env, f"{rules.NAME} (simulación): " + "\n".join(events))
    print(f"ok hasta {state.last_day}: USD {state.equity:,.2f}")
    return 0


def since_start(state: engine.State, other: engine.State) -> float | None:
    """What ``other`` gained since the day ``state`` started, or None if it wasn't running."""
    first = state.days[0]["day"] if state.days else state.last_day
    before = [d["equity"] for d in other.days if d["day"] < first]
    if not state.days or other.last_day != state.last_day:
        return None
    if not before and other.days and other.days[0]["day"] != first:
        return None
    return other.equity / (before[-1] if before else other.initial) - 1


def summary(
    state: engine.State, rules: ModuleType = engine, versus: engine.State | None = None
) -> str:
    equity, stocks = state.equity, state.benchmark
    names = {
        "SPY": "Acciones",
        "IEF": "Bonos",
        "GLD": "Oro",
        engine.CRYPTO: "Bitcoin",
        engine.CASH: "Efectivo",
    }
    lines = [
        f"{rules.NAME}: simulación al {state.last_day} (sin plata real)",
        f"  Cuenta:            USD {equity:,.2f} ({equity / state.initial - 1:+.1%})",
        f"  Todo en la bolsa:  USD {stocks:,.2f} ({stocks / state.initial - 1:+.1%})",
        f"  Caída desde el máximo: {state.drawdown:.1%} "
        f"(el freno salta en {rules.BRAKE_DRAWDOWN:.0%})",
        *(f"  {names[s]:<9} {value / equity:>5.1%}" for s, value in state.values.items()),
    ]
    if versus and (gain := since_start(state, versus)) is not None:
        lines.insert(3, f"  El cerebro, en esos mismos días: {gain:+.1%}")
    if state.braked:
        lines.append("  FRENO ACTIVADO: no compra hasta que lo rearmes.")
    elif state.rebalance_next:
        lines.append("  Compra al próximo cierre.")
    if state.trades:
        lines.append("Últimas operaciones:")
        for t in state.trades[-6:]:
            action = "compra" if t["amount"] > 0 else "venta"
            part, amount = names[t["symbol"]], abs(t["amount"])
            lines.append(f"  {t['day']} {action} {part} USD {amount:,.2f}")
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
