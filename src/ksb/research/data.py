"""Historical bars for research: Binance's public data, cached as Parquet files.

One file per symbol and timeframe under the cache directory, e.g.
``data/candles/BTCUSDT_4h.parquet``. A download resumes after the last bar
cached, so running it again only fetches what is new. Bars are closed bars only,
indexed by their opening time (UTC), with float columns: research works in
floats; prices sent to the exchange are always rebuilt as decimals.

The bot trades the pairs quoted in USDC, whose history on Binance is short and
has a gap (USDC pairs were suspended from September 2022 to 2023, and traded
thinly before 2024). Research can therefore read the same coins quoted in
another stablecoin (``research.history_quote``, USDT by default): the prices
follow each other closely (correlation of daily returns above 0.997).
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

import pandas as pd

from ksb.core.enums import Timeframe
from ksb.execution.adapters.base import MAX_CANDLES, Candle

COLUMNS = ("open", "high", "low", "close", "volume")


class CandleSource(Protocol):
    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]: ...


def history_symbol(symbol: str, quote: str | None) -> str:
    """The pair whose history stands for ``symbol``: same base, ``quote`` if given."""
    if quote is None:
        return symbol
    return f"{symbol.split('/')[0]}/{quote}"


def frame_of(candles: Sequence[Candle]) -> pd.DataFrame:
    """Bars as a float frame indexed by opening time (UTC)."""
    index = pd.DatetimeIndex([c.open_time for c in candles], name="open_time")
    if index.tz is None:
        index = index.tz_localize("UTC")
    data = {
        "open": [float(c.open) for c in candles],
        "high": [float(c.high) for c in candles],
        "low": [float(c.low) for c in candles],
        "close": [float(c.close) for c in candles],
        "volume": [float(c.volume) for c in candles],
    }
    return pd.DataFrame(data, index=index.as_unit("ns"), columns=list(COLUMNS), dtype="float64")


def empty_frame() -> pd.DataFrame:
    return frame_of([])


@dataclass(frozen=True, slots=True)
class Gap:
    """Bars missing between two bars present: from ``start`` (first missing) to ``end``."""

    start: pd.Timestamp
    end: pd.Timestamp
    bars: int


def gaps(frame: pd.DataFrame, timeframe: Timeframe) -> list[Gap]:
    """Runs of missing bars between the first and the last bar of ``frame``."""
    if len(frame) < 2:
        return []
    step = pd.Timedelta(seconds=timeframe.seconds)
    times = frame.index
    deltas = times[1:] - times[:-1]
    found = []
    for position in (deltas > step).nonzero()[0]:
        missing = int(deltas[position] / step) - 1
        found.append(Gap(times[position] + step, times[position + 1] - step, missing))
    return found


class CandleCache:
    """Parquet files of closed bars, one per symbol and timeframe."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, symbol: str, timeframe: Timeframe) -> Path:
        return self.root / f"{symbol.replace('/', '')}_{timeframe.value}.parquet"

    def load(self, symbol: str, timeframe: Timeframe) -> pd.DataFrame:
        path = self.path(symbol, timeframe)
        if not path.exists():
            return empty_frame()
        frame = pd.read_parquet(path)
        frame.index = pd.DatetimeIndex(frame.index, name="open_time").as_unit("ns")
        return frame[list(COLUMNS)].astype("float64")

    def save(self, symbol: str, timeframe: Timeframe, frame: pd.DataFrame) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path(symbol, timeframe)
        # Never a half-written cache file, even with two downloads at once (ksb data
        # download while /backtest updates): each writes its own file, the last rename wins.
        partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
        frame.to_parquet(partial)
        partial.replace(path)

    def update(
        self,
        source: CandleSource,
        symbol: str,
        timeframe: Timeframe,
        *,
        since: datetime,
    ) -> pd.DataFrame:
        """Fetch the bars after the last one cached (or from ``since``) and save them all."""
        cached = self.load(symbol, timeframe)
        step = timedelta(seconds=timeframe.seconds)
        start = since if cached.empty else cached.index[-1].to_pydatetime() + step
        fetched: list[Candle] = []
        while True:
            batch = source.fetch_candles(symbol, timeframe, start=start, limit=MAX_CANDLES)
            fetched.extend(batch)
            if len(batch) < MAX_CANDLES:
                break
            start = batch[-1].open_time + step
        if not fetched:
            return cached
        frame = frame_of(fetched)
        merged = frame if cached.empty else pd.concat([cached, frame])
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        self.save(symbol, timeframe, merged)
        return merged


class HistoricalBars:
    """Bars of the basket from the cache, read through ``history_symbol``; loaded once."""

    def __init__(self, cache: CandleCache, quote: str | None) -> None:
        self.cache = cache
        self.quote = quote
        self._frames: dict[tuple[str, Timeframe], pd.DataFrame] = {}

    def bars(self, symbol: str, timeframe: Timeframe) -> pd.DataFrame:
        key = (symbol, timeframe)
        if key not in self._frames:
            frame = self.cache.load(history_symbol(symbol, self.quote), timeframe)
            if frame.empty:
                raise LookupError(
                    f"nessuna candela di {history_symbol(symbol, self.quote)} {timeframe}: "
                    "lancia prima ksb data download"
                )
            self._frames[key] = frame
        return self._frames[key]
