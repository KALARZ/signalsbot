"""Technical indicators on pandas series, computed from past and current bars only.

Every value at a bar uses that bar and the ones before it, never a later one:
a signal read at the close of a bar is the same in a backtest and live. The
smoothed indicators (EMA, Wilder's averages) start from the first bar given and
forget it exponentially: after five times their period the start no longer
matters, which is why live trading loads that much history first.

Kept here, in a few lines each, instead of pandas-ta or TA-Lib: the formulas
are the standard ones (Wilder for RSI, ATR and ADX), and owning them means the
backtest and the live engine cannot disagree because of a library version.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ksb.core.enums import Timeframe


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def wilder(series: pd.Series, period: int) -> pd.Series:
    """Wilder's smoothing (an EMA with alpha 1/period)."""
    return series.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def true_range(bars: pd.DataFrame) -> pd.Series:
    previous = bars["close"].shift(1)
    ranges = pd.concat(
        [
            bars["high"] - bars["low"],
            (bars["high"] - previous).abs(),
            (bars["low"] - previous).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1, skipna=True)


def atr(bars: pd.DataFrame, period: int) -> pd.Series:
    return wilder(true_range(bars), period)


def rsi(close: pd.Series, period: int) -> pd.Series:
    delta = close.diff()
    gain = wilder(delta.clip(lower=0), period)
    loss = wilder((-delta).clip(lower=0), period)
    with np.errstate(divide="ignore", invalid="ignore"):
        value = 100 - 100 / (1 + gain / loss)
    return value.where(loss > 0, 100.0).where(gain.notna())


def adx(bars: pd.DataFrame, period: int) -> pd.DataFrame:
    """Average directional index with +DI and -DI (Wilder): columns adx, plus_di, minus_di."""
    up = bars["high"].diff()
    down = -bars["low"].diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    tr = wilder(true_range(bars), period)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = 100 * wilder(plus_dm, period) / tr
        minus_di = 100 * wilder(minus_dm, period) / tr
        dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di)
    return pd.DataFrame(
        {
            "adx": wilder(dx.fillna(0.0).where(tr.notna()), period),
            "plus_di": plus_di,
            "minus_di": minus_di,
        }
    )


def bollinger(close: pd.Series, period: int, width: float) -> pd.DataFrame:
    """Middle band (SMA) and the bands ``width`` population standard deviations away."""
    middle = sma(close, period)
    deviation = close.rolling(period, min_periods=period).std(ddof=0)
    return pd.DataFrame(
        {"middle": middle, "upper": middle + width * deviation, "lower": middle - width * deviation}
    )


def highest(series: pd.Series, period: int) -> pd.Series:
    """Highest value of the ``period`` bars before this one (this bar excluded)."""
    return series.rolling(period, min_periods=period).max().shift(1)


def lowest(series: pd.Series, period: int) -> pd.Series:
    """Lowest value of the ``period`` bars before this one (this bar excluded)."""
    return series.rolling(period, min_periods=period).min().shift(1)


def roc(close: pd.Series, period: int) -> pd.Series:
    """Rate of change over ``period`` bars, as a fraction (0.1 = +10%)."""
    return close / close.shift(period) - 1


def known_at_close(
    values: pd.Series | pd.DataFrame,
    timeframe: Timeframe,
    index: pd.DatetimeIndex,
    target: Timeframe,
) -> pd.Series | pd.DataFrame:
    """Values of a longer timeframe as known at the close of each bar of ``index``.

    A bar of ``timeframe`` is known once it has closed: each bar of ``target``
    gets the latest one closed by its own close, never the one still forming.
    """
    if timeframe.seconds < target.seconds:
        raise ValueError("known_at_close aligns a longer timeframe onto a shorter one")
    closes = values.index + pd.Timedelta(seconds=timeframe.seconds)
    source = values.set_axis(closes)
    wanted = index + pd.Timedelta(seconds=target.seconds)
    position = source.index.searchsorted(wanted, side="right") - 1
    taken = source.iloc[np.clip(position, 0, None)]
    aligned = taken.set_axis(index)
    return (
        aligned.where(pd.Series(position >= 0, index=index), np.nan)
        if isinstance(aligned, pd.Series)
        else aligned.where(pd.Series(position >= 0, index=index), axis=0)
    )
