"""Mean reversion: Bollinger Bands and RSI, only inside an uptrend.

Logic: buy a sharp dip, when the close falls below the lower Bollinger band and
the RSI is oversold, provided the price is still above its long moving average
(a dip in an uptrend, not a falling market). Out when the close is back above
the middle band, at the stop (a multiple of the ATR below), or after
``max_bars`` bars at most.

Works in uptrends with pullbacks and in calm ranges: overreactions are bought
back within a few days. Fails when a dip is the start of a crash (2021-05,
2022): the trend filter lets the first leg through, and the stop is paid.
Many trades with small gains: costs weigh more than in the other strategies.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

import pandas as pd
from pydantic import Field

from ksb.strategies import indicators as ind
from ksb.strategies.base import Bars, Grid, Strategy, StrategyParams, frame


class ReversionParams(StrategyParams):
    bb_period: Annotated[int, Field(ge=5, le=100)] = 20
    bb_std: Annotated[float, Field(gt=0, le=5)] = 2.0
    rsi_period: Annotated[int, Field(ge=2, le=50)] = 14
    rsi_max: Annotated[float, Field(gt=0, lt=100)] = 30.0
    trend_period: Annotated[int, Field(ge=0, le=400)] = 200  # 0: no trend filter
    atr_period: Annotated[int, Field(ge=5, le=100)] = 14
    stop_atr: Annotated[float, Field(gt=0, le=10)] = 2.5
    max_bars: Annotated[int, Field(ge=1, le=500)] = 30


class MeanReversionBbRsi(Strategy[ReversionParams]):
    kind = "bollinger_rsi_reversion"
    title = "Mean reversion Bollinger + RSI"
    Params = ReversionParams
    GRID: ClassVar[Grid] = {
        "bb_std": [1.5, 2.0, 2.5],
        "rsi_max": [25.0, 30.0, 35.0],
        "stop_atr": [2.0, 3.0],
    }

    def lookback(self) -> int:
        p = self.params
        return max(p.bb_period, p.rsi_period * 3, p.trend_period, p.atr_period)

    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        p = self.params
        bars = market.bars(symbol, self.timeframe)
        close = bars["close"]
        bands = ind.bollinger(close, p.bb_period, p.bb_std)
        oversold = ind.rsi(close, p.rsi_period) < p.rsi_max
        uptrend = close > ind.sma(close, p.trend_period) if p.trend_period else close > 0
        atr = ind.atr(bars, p.atr_period)
        return frame(
            bars.index,
            price=close,
            entry=(close < bands["lower"]) & oversold & uptrend,
            exit=close > bands["middle"],
            stop=close - p.stop_atr * atr,
        )
