"""Past prices: loading, resampling and merging into one stream.

Two file formats are read, both plain or compressed:

* Binance's public monthly files (``BTCUSDT-1m-2026-01.zip``).
* What ``scripts/download_alpaca_bars.py`` writes (``AAPL-1m.csv.gz``).

In both, a row starts with ``open time, open, high, low, close, volume``. The
time is epoch seconds, milliseconds or microseconds.
"""

from __future__ import annotations

import csv
import gzip
import io
import re
import zipfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from operator import attrgetter
from typing import TYPE_CHECKING

from feeds.aggregator import Bar

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from pathlib import Path

MINUTE = timedelta(minutes=1)
SUSPICIOUS_JUMP = 0.2
_MONTH = re.compile(r"-(\d{4}-\d{2})\.")  # in the name of Binance's monthly files


def load_bars(folder: Path, symbol: str, start: datetime, end: datetime) -> list[Bar]:
    """One-minute bars of ``symbol`` with ``start <= time < end``, oldest first."""
    files = sorted(folder.glob(f"{symbol}-1m*"))
    if not files:
        raise FileNotFoundError(f"no {symbol}-1m* files in {folder}")
    bars: dict[datetime, Bar] = {}
    for path in files:
        month = _MONTH.search(path.name)
        if month and not f"{start:%Y-%m}" <= month[1] <= f"{end:%Y-%m}":
            continue
        for row in _rows(path):
            if not row or not row[0].isdigit():
                continue  # header
            ts = _parse_time(int(row[0]))
            if start <= ts < end:
                bars[ts] = Bar(
                    symbol=symbol,
                    open=Decimal(row[1]),
                    high=Decimal(row[2]),
                    low=Decimal(row[3]),
                    close=Decimal(row[4]),
                    volume=int(float(row[5])),
                    bucket_start=ts,
                    bucket_end=ts + MINUTE,
                )
    return [bars[ts] for ts in sorted(bars)]


def _rows(path: Path) -> Iterator[list[str]]:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                with archive.open(name) as raw:
                    yield from csv.reader(io.TextIOWrapper(raw, "utf-8"))
    elif path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as text:
            yield from csv.reader(text)
    else:
        with path.open(encoding="utf-8") as text:
            yield from csv.reader(text)


def _parse_time(value: int) -> datetime:
    # Binance switched from milliseconds to microseconds in 2025.
    if value >= 10**14:
        return datetime.fromtimestamp(value / 10**6, tz=UTC)
    if value >= 10**11:
        return datetime.fromtimestamp(value / 10**3, tz=UTC)
    return datetime.fromtimestamp(value, tz=UTC)


def resample(bars: Iterable[Bar], minutes: int) -> list[Bar]:
    """Group one-minute bars of one symbol into bars of ``minutes``."""
    if minutes == 1:
        return list(bars)
    width = minutes * 60
    out: list[Bar] = []
    group: list[Bar] = []
    current = -1
    for bar in bars:
        bucket = int(bar.bucket_start.timestamp()) // width
        if bucket != current and group:
            out.append(_join(group, current * width, width))
            group = []
        current = bucket
        group.append(bar)
    if group:
        out.append(_join(group, current * width, width))
    return out


def _join(group: list[Bar], start: int, width: int) -> Bar:
    begin = datetime.fromtimestamp(start, tz=UTC)
    return Bar(
        symbol=group[0].symbol,
        open=group[0].open,
        high=max(b.high for b in group),
        low=min(b.low for b in group),
        close=group[-1].close,
        volume=sum(b.volume for b in group),
        bucket_start=begin,
        bucket_end=begin + timedelta(seconds=width),
    )


def merge(series: Sequence[Sequence[Bar]]) -> list[tuple[Bar, Bar]]:
    """All symbols in time order, each bar with the next one of its symbol.

    The last bar of every symbol is left out: with no next bar, an order sent
    at its close would have no price to fill at.
    """
    pairs = [
        (bar, following)
        for bars in series
        for bar, following in pairwise(bars)
    ]
    by_close = attrgetter("bucket_end", "symbol")
    return sorted(pairs, key=lambda pair: by_close(pair[0]))


def check_bars(bars: Sequence[Bar]) -> list[str]:
    """Problems that would invent or hide profits. Empty when the prices look sane."""
    problems = []
    broken = sum(
        not 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high for b in bars
    )
    if broken:
        problems.append(f"{broken} velas con precios imposibles")
    jumps = [
        after
        for before, after in pairwise(bars)
        if abs(float(after.open / before.close) - 1) > SUSPICIOUS_JUMP
    ]
    if jumps:
        first = f"{jumps[0].bucket_start:%Y-%m-%d}"
        problems.append(
            f"{len(jumps)} saltos de más de {SUSPICIOUS_JUMP:.0%} entre velas, el primero el "
            f"{first}: confirmar que sea una noticia y no un split sin ajustar"
        )
    per_day = Counter(b.bucket_start.date() for b in bars)
    if per_day:
        usual = Counter(per_day.values()).most_common(1)[0][0]
        short = sum(count < usual * 0.5 for count in list(per_day.values())[1:-1])
        if short:
            problems.append(f"{short} días con menos de la mitad de las velas")
    return problems
