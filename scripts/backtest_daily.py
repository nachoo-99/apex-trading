#!/usr/bin/env python3
"""Try the daily strategies of Chan, ch. 4 and 6, on many years of prices.

    python3 scripts/download_daily_bars.py --out daily SYMBOLS...   (see --list)
    python -m scripts.backtest_daily --data daily

The book came out in 2013, so everything from that year on is a test its author
could not have fitted. The years before only show if the book's numbers repeat.
"""

from __future__ import annotations

import argparse
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from backtest import daily
from backtest.report import Performance, performance
from backtest.significance import empirical_p, gaussian_p

if TYPE_CHECKING:
    from collections.abc import Callable


def _words(text: str) -> list[str]:
    return text.split()


FUNDS = _words("SPY IWM EFA EEM VNQ TLT IEF LQD GLD DBC")
SECTORS = _words("XLB XLE XLF XLI XLK XLP XLU XLV XLY")
COUNTRIES = _words(
    "EWA EWC EWG EWH EWJ EWU EWQ EWP EWI EWD EWL EWN EWO EWK EWM EWS EWT EWY EWZ EWW EZA"
)
# The S&P 100 of late 2012, written from memory, less the companies the source no
# longer has. The missing ones were bought or went under, so results look better
# than they would have been.
STOCKS = _words(
    "AAPL ABT ACN AEP AIG ALL AMGN AMZN APA AXP BA BAC BAX BLK BMY BRK-B C CAT CL CMCSA COF COP "
    "COST CSCO CVS CVX DD DIS DVN EBAY EMR EXC F FCX FDX GD GE GILD GOOG GS HAL HD HON HPQ IBM "
    "INTC JNJ JPM KO LLY LMT LOW MA MCD MDLZ MDT MET MMM MO MRK MS MSFT NKE NOV NSC ORCL OXY PEP "
    "PFE PG QCOM RTX SBUX SLB SO SPG T TGT TXN UNH UNP UPS USB V VZ WFC WMB WMT XOM"
)
# Other companies of the S&P 500 of those years, also from memory. They were added
# after seeing the results of the gap strategies on the first list, to check them
# on prices that had no part in choosing them.
MORE_STOCKS = _words(
    "A ADBE ADI ADM ADP ADSK AEE AFL AIV AIZ AKAM ALB ALK AMAT AMD AME AMP AMT AN ANF AON APD "
    "APH ARE ATI AVY AZO BBY BDX BEN BF-B BIIB BIO BKNG BSX BWA BXP CAG CAH CB CBRE CCI CCL CF "
    "CHD CHRW CI CINF CLF CLX CME CMG CMI CMS CNC CNP CNX CPB CRM CSX CTAS CTSH DE DGX DHI DHR "
    "DLTR DOV DRI DTE DUK DVA ECL ED EFX EIX EL EMN EOG EQIX EQT ES ESS ETN ETR EW EXPD EXPE "
    "FAST FE FFIV FHN FIS FITB FLR FLS FMC FSLR FTI GAP GIS GLW GME GNW GPC GWW HAS HBAN HIG "
    "HOG HRB HRL HST HSY HUM ICE IFF INTU IP IRM ISRG ITW IVZ JBL JCI KEY KIM KLAC KMB KMX KR "
    "KSS L LEN LH LHX LNC LRCX LUV M MAR MAS MAT MCHP MCK MCO MKC MNST MOS MSI MTB MU NDAQ NEE "
    "NEM NFLX NI NOC NRG NTAP NTRS NUE NVDA NWL OI OKE OMC ORLY PAYX PBI PCAR PCG PEG PFG PGR "
    "PH PHM PKG PLD PNC PNR PNW PPG PPL PRU PSA PVH PWR R RF RHI RL ROK ROP ROST RRC RSG SHW "
    "SJM SLM SNA SPGI SRE STT STX STZ SWK SYK SYY TAP TDC TER TFC TJX TMO TPR TRIP TROW TRV TSN "
    "TXT UHS UNM URBN VFC VLO VMC VNO VRSN VTR WAT WDC WEC WELL WHR WM WY WYNN XEL XRX XYL YUM "
    "ZBH ZION"
)
CRYPTO = ["BTC-USD", "ETH-USD"]
# The largest coins of late 2017 that Binance trades, including those that sank.
COINS = [
    f"{coin}-USD"
    for coin in _words("BTC ETH XRP LTC BCH ADA XLM NEO EOS DASH TRX ETC BNB QTUM ZEC")
]

BOOK_YEAR = "2013-01-01"
WARM_UP = np.timedelta64(400, "D")
LUCK = 0.01
_MIN_SHIFT = 60


@dataclass(slots=True, frozen=True)
class Variant:
    name: str
    symbols: list[str]
    strategy: Callable[[daily.Panel], daily.Positions]
    first: str  # first day with prices for every symbol
    cost_bps: float = 2
    borrow: float = 0.005
    pays_cash: bool = True


VARIANTS = [
    Variant(
        "tendencia, fondos, sube y baja", FUNDS, partial(daily.trend, short=True), "2006-02-06"
    ),
    Variant(
        "tendencia, fondos, solo compra", FUNDS, partial(daily.trend, short=False), "2006-02-06"
    ),
    Variant(
        "tendencia, BTC y ETH, solo compra",
        CRYPTO,
        partial(daily.trend, short=False),
        "2017-11-09",
        cost_bps=11,
        pays_cash=False,
    ),
    # The same rule with the fastest pair of periods of the book (table 6.2).
    Variant(
        "tendencia rápida, BTC y ETH, solo compra",
        CRYPTO,
        partial(daily.trend, short=False, lookback=100, hold=10),
        "2017-11-09",
        cost_bps=11,
        pays_cash=False,
    ),
    Variant(
        "tendencia, 15 monedas, solo compra",
        COINS,
        partial(daily.trend, short=False),
        "2017-11-09",
        cost_bps=15,
        pays_cash=False,
    ),
    Variant(
        "las 3 monedas más fuertes, solo compra",
        COINS,
        partial(daily.strongest, count=3, short=False),
        "2017-11-09",
        cost_bps=15,
        pays_cash=False,
    ),
    Variant(
        "los más fuertes, sectores y países",
        SECTORS + COUNTRIES,
        partial(daily.strongest, count=3),
        "2003-02-07",
    ),
    Variant("los más fuertes, acciones", STOCKS, partial(daily.strongest, count=9), "2008-03-19"),
    Variant("rezagadas, cierre a cierre", STOCKS, daily.laggards, "2008-03-19"),
    Variant("rezagadas, en el día", STOCKS, daily.laggards_at_open, "2008-03-19"),
    Variant("comprar el hueco", STOCKS, partial(daily.gap, short=False), "2008-03-19"),
    Variant("vender el hueco", STOCKS, partial(daily.gap, short=True), "2008-03-19"),
    Variant("par Australia y Canadá", ["EWA", "EWC"], daily.pair, "2003-01-02"),
    Variant(
        "comprar el hueco, otras empresas",
        MORE_STOCKS,
        partial(daily.gap, short=False),
        "2011-12-21",
    ),
    Variant(
        "vender el hueco, otras empresas",
        MORE_STOCKS,
        partial(daily.gap, short=True),
        "2011-12-21",
    ),
]


@dataclass(slots=True, frozen=True)
class Job:
    folder: Path
    variant: Variant
    start: str
    end: str


@dataclass(slots=True, frozen=True)
class Result:
    own: Performance
    hold: Performance
    excess: float  # yearly Sharpe over cash
    hold_excess: float
    gross: float  # same before costs and borrowing
    turnover: float  # times the account is traded per day
    gaussian: float
    by_year: dict[int, float]


class Market:
    """Prices of a job, with what is needed to score positions on them."""

    def __init__(self, job: Job) -> None:
        self.variant = job.variant
        before = str(np.datetime64(job.start) - WARM_UP)
        self.panel = daily.load_panel(
            job.folder, job.variant.symbols, max(before, job.variant.first), job.end
        )
        # The first day scored comes after a year of prices, even without a warm-up.
        self.skip = max(int(np.searchsorted(self.panel.days, np.datetime64(job.start))), 253)
        self.cash = daily.cash_returns(job.folder, self.panel.days)

    def returns(
        self, panel: daily.Panel, positions: daily.Positions, *, free: bool = False
    ) -> np.ndarray:
        v = self.variant
        return daily.account_returns(
            panel,
            positions,
            cost_bps=0 if free else v.cost_bps,
            borrow=0 if free else v.borrow,
            cash=self.cash if v.pays_cash else 0,
        )[self.skip :]

    def excess(self, returns: np.ndarray) -> float:
        over = returns - self.cash[self.skip :]
        per_year = 365.25 if self.variant.symbols[0].endswith("-USD") else 252
        return float(over.mean() / over.std(ddof=1) * np.sqrt(per_year)) if over.std() else 0.0


def evaluate(job: Job) -> Result:
    market = Market(job)
    positions = job.variant.strategy(market.panel)
    returns = market.returns(market.panel, positions)
    cash = market.cash[market.skip :]
    free = replace(job.variant, cost_bps=0, borrow=0)
    market_hold = Market(replace(job, variant=free))
    hold = market_hold.returns(market.panel, daily.buy_and_hold(market.panel))
    days = market.panel.days[market.skip :].astype(object).tolist()
    years = market.panel.days[market.skip :].astype("datetime64[Y]").astype(int) + 1970
    traded = np.abs(positions.intraday - positions.overnight).sum(1)[1:]
    traded = traded + np.abs(positions.overnight[1:] - positions.intraday[:-1]).sum(1)
    own = performance(days, returns, hold)
    over_cash = performance(days, returns - cash, hold - cash)
    own = replace(own, information_ratio=over_cash.information_ratio)
    return Result(
        own=own,
        hold=performance(days, hold, hold),
        excess=market.excess(returns),
        hold_excess=market.excess(hold),
        gross=market.excess(market.returns(market.panel, positions, free=True)),
        turnover=float(traded[market.skip :].mean()),
        gaussian=gaussian_p((returns - cash).tolist()),
        by_year={int(y): float(np.prod(1 + returns[years == y]) - 1) for y in np.unique(years)},
    )


def by_chance(job: Job, seeds: range) -> tuple[list[float], list[float]]:
    """Sharpe on shuffled prices, and with the real positions moved to other days."""
    market = Market(job)
    positions = job.variant.strategy(market.panel)
    scored = len(market.panel.days) - market.skip
    shuffled, moved = [], []
    for seed in seeds:
        fake = market.panel.shuffled(seed)
        shuffled.append(market.excess(market.returns(fake, job.variant.strategy(fake))))
        days = int(np.random.default_rng(seed).integers(_MIN_SHIFT, scored - _MIN_SHIFT))
        other = positions.shifted(days, start=market.skip)
        moved.append(market.excess(market.returns(market.panel, other)))
    return shuffled, moved


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=Path)
    parser.add_argument("--list", action="store_true", help="print the symbols to download")
    parser.add_argument("--end", default="2026-12-01")
    parser.add_argument("--simulations", type=int, default=2000)
    parser.add_argument("--jobs", type=int, default=os.cpu_count())
    parser.add_argument("--only", nargs="+", type=int, help="variant numbers, from 1")
    args = parser.parse_args()
    if args.list:
        print(*FUNDS, *SECTORS, *COUNTRIES, *STOCKS, *MORE_STOCKS, *COINS, "^IRX")
        return
    if args.data is None:
        parser.error("--data is required")
    chosen = [VARIANTS[i - 1] for i in args.only] if args.only else VARIANTS
    limit = LUCK / len(VARIANTS)  # trying many things makes one lucky result likelier
    with ProcessPoolExecutor(args.jobs) as pool:
        for title, start, end in (
            ("Años del libro, hasta 2012", "2000-01-01", BOOK_YEAR),
            ("Después del libro, desde 2013", BOOK_YEAR, args.end),
        ):
            print(f"\n{title}")
            for variant in chosen:
                if variant.first >= str(np.datetime64(end) - 2 * WARM_UP):
                    continue
                job = Job(args.data, variant, start, end)
                _print(variant, pool.submit(evaluate, job).result())
                if start == BOOK_YEAR:
                    size = -(-args.simulations // args.jobs)
                    parts = pool.map(
                        by_chance,
                        [job] * args.jobs,
                        [range(i * size, (i + 1) * size) for i in range(args.jobs)],
                    )
                    _print_luck(pool.submit(evaluate, job).result(), list(parts), limit)


def _print(variant: Variant, r: Result) -> None:
    print(f"\n{variant.name}")
    for label, p in (("  estrategia", r.own), ("  comprar y esperar", r.hold)):
        print(
            f"{label:20} {p.yearly:+7.1%} por año, Sharpe {p.sharpe:5.2f}, caída máxima "
            f"{p.drawdown:5.1%}, {p.days_under_water} días sin nuevo máximo"
        )
    print(
        f"  Sharpe sobre el efectivo {r.excess:.2f} (sin costos {r.gross:.2f}; esperar "
        f"{r.hold_excess:.2f}), ajustado por mercado {r.own.information_ratio:.2f}, "
        f"opera {r.turnover:.1%} de la cuenta por día"
    )
    print("  por año: " + " ".join(f"{y}:{v:+.0%}" for y, v in r.by_year.items()))


def _print_luck(r: Result, parts: list[tuple[list[float], list[float]]], limit: float) -> None:
    shuffled = empirical_p([v for part in parts for v in part[0]], r.excess)
    moved = empirical_p([v for part in parts for v in part[1]], r.excess)
    passes = max(r.gaussian, shuffled, moved) < limit
    print(
        f"  azar: gaussiana p={r.gaussian:.4f}, precios mezclados p={shuffled:.4f}, "
        f"otros días p={moved:.4f} (límite {limit:.4f}) → {'PASA' if passes else 'no pasa'}"
    )


if __name__ == "__main__":
    main()
