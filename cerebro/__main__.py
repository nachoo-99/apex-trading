"""``python3 -m cerebro correr | estado | detalle | rearmar``. Only the standard library is used."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from cerebro import engine
from cerebro.prices import alpaca_fetch, daily_closes

INITIAL_AMOUNT = 10_000.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cerebro", description="Reglas diarias, en simulación.")
    parser.add_argument("command", choices=["correr", "estado", "detalle", "rearmar"])
    parser.add_argument("--state", type=Path, default=Path("/var/lib/apex-cerebro/estado.json"))
    parser.add_argument("--env", type=Path, default=Path(".env"), help="claves del bot")
    args = parser.parse_args(argv)
    if args.command == "correr":
        return run(args.state, read_env(args.env))
    state = load(args.state)
    if state is None:
        sys.exit("Todavía no arrancó.")
    if args.command == "rearmar":
        if not state.braked:
            sys.exit("El freno no está activado: no hay nada para rearmar.")
        engine.rearm(state)
        save(args.state, state)
        print("Freno rearmado. Al próximo cierre vuelve a invertir.")
        print(f"El {engine.BRAKE_DRAWDOWN:.0%} se cuenta de nuevo desde USD {state.equity:,.2f}.")
        return 0
    print(summary(state))
    if args.command == "detalle":
        print(detail(state))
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
            events = engine.advance(state, closes)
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


def summary(state: engine.State) -> str:
    equity, stocks = state.equity, state.benchmark
    names = {
        "SPY": "Acciones",
        "IEF": "Bonos",
        "GLD": "Oro",
        engine.CRYPTO: "Bitcoin",
        engine.CASH: "Efectivo",
    }
    lines = [
        f"Simulación al {state.last_day} (sin plata real)",
        f"  Cuenta:            USD {equity:,.2f} ({equity / state.initial - 1:+.1%})",
        f"  Todo en la bolsa:  USD {stocks:,.2f} ({stocks / state.initial - 1:+.1%})",
        f"  Caída desde el máximo: {state.drawdown:.1%} "
        f"(achica desde cerca de 12%, límite {engine.BRAKE_DRAWDOWN:.0%})",
        *(f"  {names[s]:<9} {value / equity:>5.1%}" for s, value in state.values.items()),
    ]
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
