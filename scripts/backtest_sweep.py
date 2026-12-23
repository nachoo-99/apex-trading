#!/usr/bin/env python3
"""Look for a strategy among thousands, with the last years locked away.

    python -m scripts.backtest_sweep search --data daily --out finalists.json
    python -m scripts.backtest_sweep exam --data daily --finalists finalists.json

``search`` never loads the reserved years. ``exam`` tries the ten finalists on
them. Running it again after changing the rules would use those years up: a new
search needs new data. Needs ``uv sync --extra backtest``.
"""

from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path

import numpy as np

from backtest import daily, sweep
from backtest.report import max_drawdown
from backtest.significance import gaussian_p
from scripts.backtest_daily import COINS, COUNTRIES, FUNDS, MORE_STOCKS, SECTORS, STOCKS

FINALISTS = 10
LUCK = 0.01
WARM_UP = 260  # days before the first one that counts, for the slowest averages


@dataclass(slots=True, frozen=True)
class Market:
    name: str
    symbols: list[str]
    first: str
    reserved: str  # from this day on, only the exam looks
    cost_bps: float
    days_per_year: float = 252
    pays_cash: bool = True


# Companies of the lists that already traded in 2004. The rest would shorten the search.
YOUNG = {"AIZ", "AMP", "CBRE", "CF", "CMG", "CRM", "EXPE", "FSLR", "GNW", "GOOG", "ICE", "MA"}
YOUNG |= {"TDC", "TRIP", "V", "XYL"}

MARKETS = [
    Market("fondos diversos", FUNDS, "2006-02-06", "2020-01-01", 2),
    Market("sectores y países", SECTORS + COUNTRIES, "2003-02-07", "2020-01-01", 2),
    Market(
        "acciones",
        [s for s in STOCKS + MORE_STOCKS if s not in YOUNG],
        "2004-01-02",
        "2020-01-01",
        2,
    ),
    Market("monedas", COINS, "2017-11-09", "2022-01-01", 15, 365.25, pays_cash=False),
]


def load(folder: Path, market: Market, end: str) -> tuple[daily.Panel, np.ndarray]:
    panel = daily.load_panel(folder, market.symbols, market.first, end)
    return panel, daily.cash_returns(folder, panel.days)


def over_cash(folder: Path, end: str, job: tuple[Market, list[sweep.Config]]) -> np.ndarray:
    market, chosen = job
    panel, cash = load(folder, market, end)
    if market.pays_cash:
        return sweep.run(panel, chosen, cost_bps=market.cost_bps, cash=cash)
    returns = sweep.run(panel, chosen, cost_bps=market.cost_bps, cash=np.zeros_like(cash))
    return returns - cash[:, None]


def holding(folder: Path, market: Market, end: str) -> tuple[np.ndarray, np.ndarray]:
    """Days, and what the same money in every symbol makes over cash."""
    panel, cash = load(folder, market, end)
    whole = (1 + panel.overnight) * (1 + panel.intraday) - 1
    return panel.days, whole.mean(1) - cash


def search(folder: Path, out: Path, jobs: int, simulations: int) -> None:
    tried, scores, betas = [], [], []
    with ProcessPoolExecutor(jobs) as pool:
        for market in MARKETS:
            chosen = sweep.configs(short=market.pays_cash)
            parts = [(market, chosen[n::jobs]) for n in range(jobs)]
            # Interleaved, so every process gets rules of every kind.
            order = [c for _, part in parts for c in part]
            work = partial(over_cash, folder, market.reserved)
            returns = np.hstack(list(pool.map(work, parts)))[WARM_UP:]
            _, hold = holding(folder, market, market.reserved)
            extra, beta = sweep.alpha(returns, hold[WARM_UP:])
            score = sweep.t_stat(extra)
            best = sweep.best_by_luck(extra, simulations=simulations)
            tried += [(market, config) for config in order]
            scores.append(score)
            betas.append(beta)
            print(
                f"{market.name}: {len(order)} combinaciones en {len(extra)} días. Mejor t "
                f"{score.max():.2f}; por azar, la mejor llega a {np.quantile(best, 0.95):.2f} "
                f"una de cada 20 veces (p={(best >= score.max()).mean():.3f}). "
                f"Con t sobre 2: {(score > 2).sum()}",
                flush=True,
            )
    score, beta = np.concatenate(scores), np.concatenate(betas)
    print(f"\nTotal: {len(score)} combinaciones.\n\nFinalistas:")
    seen: set[tuple[str, str]] = set()
    finalists = []
    for n in np.argsort(-score):
        market, config = tried[n]
        if (market.name, config.rule) in seen:
            continue
        seen.add((market.name, config.rule))
        finalists.append(
            {"market": market.name, "config": asdict(config), "beta": beta[n], "t": score[n]}
        )
        print(f"  {market.name}: {config}, t={score[n]:.2f}")
        if len(finalists) == FINALISTS:
            break
    out.write_text(json.dumps(finalists, indent=1, ensure_ascii=False) + "\n")


def exam(folder: Path, path: Path, end: str) -> None:
    limit = LUCK / FINALISTS
    for entry in json.loads(path.read_text()):
        market = next(m for m in MARKETS if m.name == entry["market"])
        config = sweep.Config(**entry["config"] | {"params": tuple(entry["config"]["params"])})
        returns = over_cash(folder, end, (market, [config]))
        days, hold = holding(folder, market, end)
        _, cash = load(folder, market, end)
        kept = days >= np.datetime64(market.reserved)
        extra, _ = sweep.alpha(returns[kept], hold[kept], np.array([entry["beta"]]))
        luck = sweep.best_by_luck(extra)
        t = sweep.t_stat(extra)[0]
        p = max(gaussian_p(extra[:, 0].tolist()), float((luck >= t).mean()))
        print(f"\n{market.name}: {config}")
        print(f"  búsqueda t={entry['t']:.2f}; años reservados t={t:.2f}, p={p:.4f} ", end="")
        print(f"(límite {limit:.4f}) → {'PASA' if p < limit else 'no pasa'}")
        for label, over in (("estrategia", returns[kept, 0]), ("comprar y esperar", hold[kept])):
            equity = np.cumprod(1 + over + cash[kept])
            yearly = equity[-1] ** (market.days_per_year / len(equity)) - 1
            sharpe = over.mean() / over.std(ddof=1) * np.sqrt(market.days_per_year)
            fall = max_drawdown([1.0, *equity])
            print(f"  {label}: {yearly:+.1%} por año, Sharpe {sharpe:.2f}, caída {fall:.1%}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("stage", choices=("search", "exam"))
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=Path("finalists.json"))
    parser.add_argument("--finalists", type=Path, default=Path("finalists.json"))
    parser.add_argument("--end", default="2026-12-01")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--simulations", type=int, default=2000)
    args = parser.parse_args()
    if args.stage == "search":
        search(args.data, args.out, args.jobs, args.simulations)
    else:
        exam(args.data, args.finalists, args.end)


if __name__ == "__main__":
    main()
