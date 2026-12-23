"""Replay past prices through the bot and say whether its strategies make money.

    python scripts/backtest.py --data data/klines --symbols BTCUSDT ETHUSDT SOLUSDT \\
        --start 2025-01 --end 2026-12 --minutes 15 60 240 --cost-bps 11 --no-short

With several bar lengths, each period is also traded with the one that did best
in the periods before it (walk-forward). See BACKTEST.md for the price files and
how to read the output.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import pickle
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from functools import lru_cache, partial
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import structlog

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from backtest.data import check_bars, load_bars, merge, resample  # noqa: E402
from backtest.replay import Replay, ReplayResult, SharedFeatures, replay  # noqa: E402
from backtest.report import (  # noqa: E402
    Performance,
    TradeStats,
    check_model,
    performance,
    trade_stats,
)
from backtest.significance import (  # noqa: E402
    RandomEntries,
    empirical_p,
    gaussian_p,
    random_entries,
    shuffle_bars,
)
from config import Settings, get_settings  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

    from feeds.aggregator import Bar
    from models import Trade

CASH = 100_000.0
MAX_P = 0.01  # Chan's threshold
RANDOM_ENTRIES = 5000


@dataclass(slots=True, frozen=True)
class Job:
    data: Path
    symbols: tuple[str, ...]
    start: datetime
    end: datetime
    minutes: int
    cost_bps: float
    allow_short: bool
    strategies: tuple[str, ...] = ()  # empty: those enabled in the settings


@dataclass(slots=True)
class PeriodResult:
    job: Job
    bot: ReplayResult  # as configured, brake re-armed daily
    signals: ReplayResult  # brake off, with costs
    free: ReplayResult  # brake off, no costs
    days: list[date]
    returns: list[float]  # of the bot, per day
    hold: list[float]  # of buying every symbol and doing nothing, per day
    luck: dict[str, RandomEntries]  # by strategy
    problems: list[str] = field(default_factory=list)


def main() -> int:
    args = _parse_args()
    months = _months(args.start, args.end)
    size = args.period_months
    jobs = [
        Job(
            data=args.data,
            symbols=tuple(args.symbols),
            start=months[i],
            end=months[min(i + size, len(months) - 1)],
            minutes=minutes,
            cost_bps=args.cost_bps,
            allow_short=not args.no_short,
            strategies=tuple(args.strategies),
        )
        for minutes in args.minutes
        for i in range(0, len(months) - 1, size)
    ]
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(run_period, jobs))
        variants = {
            m: [r for r in results if r.job.minutes == m and r.days] for m in args.minutes
        }
        if not all(variants.values()):
            sys.exit("ERROR: no hay precios en esas fechas")
        best = max(variants, key=lambda m: _performance(variants[m]).sharpe)
        shuffled = None
        if args.simulations:
            whole = replace(jobs[0], minutes=best, start=args.start, end=args.end)
            shuffled = _shuffled_p(pool, whole, args.simulations)
    if args.save:
        args.save.write_bytes(pickle.dumps(results))
    _print(variants, best, shuffled, get_settings())
    return 0


# ---------------------------------------------------------------------------
# Work done in other processes
# ---------------------------------------------------------------------------


def run_period(job: Job) -> PeriodResult:
    settings = _prepare(job)
    series = _load(job)
    shared = SharedFeatures()
    bots = [
        Replay(settings, cost_bps=cost, rearm=rearm, allow_short=job.allow_short, shared=shared)
        for cost, rearm in ((job.cost_bps, "daily"), (job.cost_bps, "off"), (0, "off"))
    ]
    asyncio.run(replay(merge(series), bots))
    bot, signals, free = (b.result for b in bots)
    days = [day for day, _ in bot.equity]
    return PeriodResult(
        job,
        bot,
        signals,
        free,
        days=days,
        returns=_daily_returns(bot),
        hold=_hold_returns(series, days),
        luck={
            name: random_entries(
                _only(free, name), series, simulations=RANDOM_ENTRIES, seed=job.start.toordinal()
            )
            for name in settings.strategies
        },
        problems=[f"{bars[0].symbol}: {p}" for bars in series for p in check_bars(bars)],
    )


def _mean_return(job: Job, seed: int | None) -> float:
    """Mean daily return over the whole job, on real (None) or shuffled prices."""
    settings = _prepare(job)
    series = _load(job)
    if seed is not None:
        series = shuffle_bars(series, seed)
    bot = Replay(
        settings, cost_bps=job.cost_bps, allow_short=job.allow_short, shared=SharedFeatures()
    )
    asyncio.run(replay(merge(series), [bot]))
    return float(np.mean(_daily_returns(bot.result)))


def _shuffled_p(pool: ProcessPoolExecutor, job: Job, simulations: int) -> float:
    observed, *simulated = pool.map(partial(_mean_return, job), [None, *range(simulations)])
    return empirical_p(simulated, observed)


def _prepare(job: Job) -> Settings:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    settings = get_settings()
    strategies = {}
    for name, cfg in settings.strategies.items():
        if name not in job.strategies if job.strategies else not cfg.enabled:
            continue
        # Keep each strategy's own list where it applies.
        own = [s for s in getattr(cfg, "symbols", []) if s in job.symbols]
        strategies[name] = cfg.model_copy(
            update={"symbols": own or list(job.symbols), "enabled": True}
        )
    if missing := set(job.strategies) - set(strategies):
        raise ValueError(f"unknown strategies: {sorted(missing)}")
    return settings.model_copy(update={"strategies": strategies})


@lru_cache(maxsize=1)  # the simulations ask for the same prices every time
def _load(job: Job) -> list[list[Bar]]:
    loaded = (load_bars(job.data, symbol, job.start, job.end) for symbol in job.symbols)
    return [resample(bars, job.minutes) for bars in loaded if len(bars) > job.minutes]


def _daily_returns(result: ReplayResult) -> list[float]:
    values = [CASH, *(value for _, value in result.equity)]
    return [after / before - 1 for before, after in pairwise(values)]


def _hold_returns(series: list[list[Bar]], days: list[date]) -> list[float]:
    """Equal money in every symbol, evened out every day."""
    total = np.zeros(len(days))
    for bars in series:
        closes = {bar.bucket_end.date(): float(bar.close) for bar in bars}
        last = float(bars[0].open)
        for i, day in enumerate(days):
            price = closes.get(day, last)
            total[i] += price / last - 1
            last = price
    return list(total / len(series)) if series else []


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _print(
    variants: dict[int, list[PeriodResult]],
    best: int,
    shuffled: float | None,
    settings: Settings,
) -> None:
    job = variants[best][0].job
    shorts = "con" if job.allow_short else "sin"
    names = ", ".join(variants[best][0].luck)
    print(f"\n{', '.join(job.symbols)} | costo {job.cost_bps} bps por cada compra o venta | "
          f"{shorts} ventas en corto | {names}")

    problems = sorted({p for r in variants[min(variants)] for p in r.problems})
    print("\nControl de los precios: " + ("sin problemas" if not problems else ""))
    for problem in problems:
        print(f"  {problem}")

    print("\nEl bot tal como está configurado (freno rearmado una vez por día)")
    for minutes, periods in variants.items():
        print(f"  {minutes:4d} min            {_describe_performance(_performance(periods))}")
    hold = _performance(variants[best], hold=True)
    print(f"  comprar y esperar   {_describe_performance(hold, benchmark=True)}")

    walk = _walk_forward(variants) if len(variants) > 1 and len(variants[best]) > 1 else None
    if walk is not None:
        chosen, result = walk
        print("\nWalk-forward: cada período usa la vela que mejor anduvo en los anteriores")
        print(f"  velas elegidas {', '.join(map(str, chosen))}")
        print(f"  resultado           {_describe_performance(result)}")

    for minutes, periods in variants.items():
        _print_detail(minutes, periods, settings)

    _print_verdict(variants, best, shuffled, walk[1] if walk else None)


def _print_detail(minutes: int, periods: list[PeriodResult], settings: Settings) -> None:
    print(f"\n--- Velas de {minutes} min ---")
    for p in periods:
        print(f"  {p.job.start:%Y-%m} a {p.job.end:%Y-%m}  bot {_total(p.returns):+7.2%}  "
              f"comprar y esperar {_total(p.hold):+7.1%}  trades {len(p.bot.trades):5d}  "
              f"frenos {len(p.bot.trips):4d}")
    print("  Resultado medio por trade sin freno, en bps (1 bp = 0,01%)")
    for name in periods[0].luck:
        for label, trades in (
            ("sin costos", [t for p in periods for t in _only(p.free, name)]),
            ("con costos", [t for p in periods for t in _only(p.signals, name)]),
        ):
            print(f"    {name:15} {label}  {_describe(trade_stats(trades))}")
        print(f"    {name:15} al azar daría igual o mejor el "
              f"{_luck(periods, name).p_value:.1%} de las veces")
    if len(periods) > 1:
        _print_model(periods, settings)


def _print_model(periods: list[PeriodResult], settings: Settings) -> None:
    half = len(periods) // 2
    print(f"  Modelo de aprendizaje: entrenado hasta {periods[half].job.start:%Y-%m}, "
          "probado después")
    for name in periods[0].luck:
        check = check_model(
            [t for p in periods[:half] for t in _only(p.signals, name)],
            [t for p in periods[half:] for t in _only(p.signals, name)],
            min_samples=settings.learning.min_training_samples,
            threshold=float(settings.learning.oos_accuracy_threshold),
        )
        if not check.active:
            reason = (
                "pocos trades" if check.accuracy is None else f"precisión {check.accuracy:.1%}"
            )
            print(f"    {name}: no se activó con {check.trained_on} trades ({reason})")
            continue
        auc = "-" if check.auc is None else f"{check.auc:.3f}"
        print(f"    {name}: {check.trained_on} trades, precisión {check.accuracy:.1%} "
              f"(decir siempre 'pierde' da {check.always_lose_accuracy:.1%}), AUC {auc}")
        print(f"      todos      {_describe(check.everything)}")
        print(f"      aprobados  {_describe(check.approved)}")


def _print_verdict(
    variants: dict[int, list[PeriodResult]],
    best: int,
    shuffled: float | None,
    walk: Performance | None,
) -> None:
    periods = variants[best]
    own, hold = _performance(periods), _performance(periods, hold=True)
    limit = MAX_P / len(variants)  # the best of several tries needs stronger evidence
    luck = sum(
        (_luck(periods, name) for name in periods[0].luck),
        start=RandomEntries(0, 0.0, np.zeros(RANDOM_ENTRIES)),
    )
    checks = [
        ("gana plata después de costos", own.total > 0, f"{own.total:+.2%}"),
        ("rinde más por unidad de riesgo que comprar y esperar", own.sharpe > hold.sharpe,
         f"Sharpe {own.sharpe:.2f} contra {hold.sharpe:.2f}"),
        *_luck_check("supera al azar: ganancias diarias (gaussiana)",
                     gaussian_p([r for p in periods for r in p.returns]), limit),
        *_luck_check("supera al azar: precios mezclados", shuffled, limit),
        *_luck_check("supera al azar: entradas en cualquier momento", luck.p_value, limit),
    ]
    if walk is not None:
        checks.append(("gana en walk-forward", walk.total > 0, f"{walk.total:+.2%}"))
    print(f"\nVEREDICTO sobre la mejor variante, velas de {best} min "
          f"({len(variants)} probadas, así que p tiene que ser menor que {limit:.4f})")
    for label, passed, detail in checks:
        print(f"  {'SÍ' if passed else 'NO'}  {label}: {detail}")
    passed = all(ok for _, ok, _ in checks)
    if shuffled is None:
        print("  Falta la prueba con precios mezclados (--simulations)")
        passed = False
    print("  => " + ("PASA" if passed else "NO PASA: no hay evidencia para operar con plata real"))


def _luck_check(label: str, p: float | None, limit: float) -> list[tuple[str, bool, str]]:
    return [] if p is None else [(label, p < limit, f"p = {p:.4f}")]


def _walk_forward(
    variants: dict[int, list[PeriodResult]],
) -> tuple[list[int], Performance]:
    chosen = []
    traded = []
    for i in range(1, min(len(periods) for periods in variants.values())):
        pick = max(variants, key=lambda m, i=i: _performance(variants[m][:i]).sharpe)
        chosen.append(pick)
        traded.append(variants[pick][i])
    return chosen, _performance(traded)


def _performance(periods: Sequence[PeriodResult], *, hold: bool = False) -> Performance:
    benchmark = [r for p in periods for r in p.hold]
    own = benchmark if hold else [r for p in periods for r in p.returns]
    return performance([d for p in periods for d in p.days], own, benchmark)


def _luck(periods: Sequence[PeriodResult], strategy: str) -> RandomEntries:
    first, *others = (p.luck[strategy] for p in periods)
    return sum(others, start=first)


def _total(returns: Sequence[float]) -> float:
    return float(np.prod([1 + r for r in returns])) - 1


def _only(result: ReplayResult, strategy: str) -> list[Trade]:
    return [t for t in result.trades if t.strategy_id == strategy]


def _describe_performance(p: Performance, *, benchmark: bool = False) -> str:
    info = "" if benchmark else f"  ratio de información {p.information_ratio:+5.2f}"
    return (f"total {p.total:+7.2%}  anual {p.yearly:+7.2%}  Sharpe {p.sharpe:+5.2f}  "
            f"peor caída {p.drawdown:5.1%}  días sin recuperar {p.days_under_water:3d}{info}")


def _describe(stats: TradeStats | None) -> str:
    if stats is None:
        return "sin trades"
    return (f"{stats.mean_bps:+7.2f}  (95%: {stats.low_bps:+7.2f} a {stats.high_bps:+7.2f})  "
            f"ganadores {stats.win_rate:5.1%}  trades {stats.count}")


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument("--data", type=Path, required=True, help="folder with the price files")
    parser.add_argument("--symbols", nargs="+", required=True)
    parser.add_argument("--start", type=_month, required=True, help="first month, YYYY-MM")
    parser.add_argument("--end", type=_month, required=True, help="month to stop before, YYYY-MM")
    parser.add_argument("--period-months", type=int, default=6)
    parser.add_argument("--minutes", type=int, nargs="+", default=[1], help="bar lengths")
    parser.add_argument(
        "--simulations", type=int, default=0, help="made-up markets to run the best variant on"
    )
    parser.add_argument("--cost-bps", type=float, default=0, help="commission + spread, per side")
    parser.add_argument("--strategies", nargs="+", default=[], help="only these strategies")
    parser.add_argument("--no-short", action="store_true", help="for spot accounts")
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    parser.add_argument("--save", type=Path, help="keep every trade in a pickle")
    args = parser.parse_args()
    if args.start >= args.end:
        parser.error("--start must be before --end")
    return args


def _month(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m").replace(tzinfo=UTC)


def _months(start: datetime, end: datetime) -> list[datetime]:
    out = [start]
    while out[-1] < end:
        year, month = divmod(out[-1].month, 12)
        out.append(out[-1].replace(year=out[-1].year + year, month=month + 1))
    return out


if __name__ == "__main__":
    sys.exit(main())
