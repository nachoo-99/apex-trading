"""Replay past prices through the bot and say whether its strategies make money.

    python scripts/backtest.py --data data/klines --symbols BTCUSDT ETHUSDT SOLUSDT \\
        --start 2026-01 --end 2026-12 --cost-bps 11 --no-short

Every period runs on its own process with fresh cash. With several, the learning
model is also trained on the first half of them and tried on the rest.
See BACKTEST.md for the price files and how to read the output.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import pickle
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from backtest.data import load_bars, merge, resample  # noqa: E402
from backtest.replay import Replay, ReplayResult, SharedFeatures, replay  # noqa: E402
from backtest.report import TradeStats, check_model, max_drawdown, trade_stats  # noqa: E402
from config import Settings, get_settings  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Sequence

    from models import Trade


@dataclass(slots=True, frozen=True)
class Job:
    data: Path
    symbols: tuple[str, ...]
    start: datetime
    end: datetime
    minutes: int
    cost_bps: float
    allow_short: bool


@dataclass(slots=True)
class PeriodResult:
    job: Job
    bot: ReplayResult  # as configured, brake re-armed daily
    signals: ReplayResult  # brake off, with costs
    free: ReplayResult  # brake off, no costs
    hold: float  # buying every symbol and doing nothing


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
            minutes=args.minutes,
            cost_bps=args.cost_bps,
            allow_short=not args.no_short,
        )
        for i in range(0, len(months) - 1, size)
    ]
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        periods = list(pool.map(run_period, jobs))
    if args.save:
        args.save.write_bytes(pickle.dumps(periods))
    _print(periods, get_settings())
    return 0


def run_period(job: Job) -> PeriodResult:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    settings = _with_symbols(get_settings(), job.symbols)
    series = [
        resample(load_bars(job.data, symbol, job.start, job.end), job.minutes)
        for symbol in job.symbols
    ]
    shared = SharedFeatures()
    bots = [
        Replay(settings, cost_bps=cost, rearm=rearm, allow_short=job.allow_short, shared=shared)
        for cost, rearm in ((job.cost_bps, "daily"), (job.cost_bps, "off"), (0, "off"))
    ]
    asyncio.run(replay(merge(series), bots))
    returns = [float(bars[-1].close / bars[0].open) - 1 for bars in series if bars]
    return PeriodResult(job, *(b.result for b in bots), hold=sum(returns) / len(returns))


def _with_symbols(settings: Settings, symbols: Sequence[str]) -> Settings:
    """Keep each strategy's own list where it applies; otherwise use ``symbols``."""
    strategies = {}
    for name, cfg in settings.strategies.items():
        own = [s for s in getattr(cfg, "symbols", []) if s in symbols]
        strategies[name] = cfg.model_copy(update={"symbols": own or list(symbols)})
    return settings.model_copy(update={"strategies": strategies})


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _print(periods: list[PeriodResult], settings: Settings) -> None:
    job = periods[0].job
    shorts = "con" if job.allow_short else "sin"
    print(f"\n{', '.join(job.symbols)} | velas de {job.minutes} min | costo {job.cost_bps} bps "
          f"por operación de compra o venta | {shorts} ventas en corto")

    print("\nEl bot tal como está configurado (freno rearmado una vez por día)")
    for p in periods:
        equity = [100_000.0, *(value for _, value in p.bot.equity)]
        print(f"  {_label(p.job)}  resultado {equity[-1] / 1000 - 100:+7.2f}%  "
              f"peor caída {max_drawdown(equity):6.2%}  trades {len(p.bot.trades):5d}  "
              f"frenos {len(p.bot.trips):4d}  comprar y esperar {p.hold:+7.1%}")

    names = sorted({t.strategy_id for p in periods for t in p.signals.trades})
    print("\nCada señal, sin freno: resultado medio por trade en bps (1 bp = 0,01%)")
    for name in names:
        for p in periods:
            for label, result in (("sin costos", p.free), ("con costos", p.signals)):
                print(f"  {name:15} {_label(p.job)} {label}  {_stats(_only(result, name))}")

    if len(periods) < 2:
        return
    half = len(periods) // 2
    print(f"\nModelo de aprendizaje: entrenado hasta {periods[half].job.start:%Y-%m}, "
          "probado después")
    for name in names:
        check = check_model(
            [t for p in periods[:half] for t in _only(p.signals, name)],
            [t for p in periods[half:] for t in _only(p.signals, name)],
            min_samples=settings.learning.min_training_samples,
            threshold=float(settings.learning.oos_accuracy_threshold),
        )
        if not check.active:
            print(f"  {name}: no se activó con {check.trained_on} trades "
                  f"(precisión {check.accuracy})")
            continue
        auc = "-" if check.auc is None else f"{check.auc:.3f}"
        print(f"  {name}: {check.trained_on} trades, precisión {check.accuracy:.1%} "
              f"(decir siempre 'pierde' da {check.always_lose_accuracy:.1%}), AUC {auc}")
        print(f"    todos      {_describe(check.everything)}")
        print(f"    aprobados  {_describe(check.approved)}")


def _only(result: ReplayResult, strategy: str) -> list[Trade]:
    return [t for t in result.trades if t.strategy_id == strategy]


def _stats(trades: Sequence[Trade]) -> str:
    return _describe(trade_stats(trades))


def _describe(stats: TradeStats | None) -> str:
    if stats is None:
        return "sin trades"
    return (f"{stats.mean_bps:+7.2f}  (95%: {stats.low_bps:+7.2f} a {stats.high_bps:+7.2f})  "
            f"ganadores {stats.win_rate:5.1%}  trades {stats.count}")


def _label(job: Job) -> str:
    return f"{job.start:%Y-%m} a {job.end:%Y-%m}"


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
    parser.add_argument("--minutes", type=int, default=1, help="bar length")
    parser.add_argument("--cost-bps", type=float, default=0, help="commission + spread, per side")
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
