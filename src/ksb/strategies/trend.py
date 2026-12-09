"""Trend following: crossing of two EMAs, confirmed by the ADX.

Logic: a long position when the fast EMA is above the slow one and the ADX says
the move is a trend (ADX above a threshold, +DI above -DI); the entry comes on
the first bar where all of this holds. Out when the fast EMA falls below the
slow one, or at the stop (a multiple of the ATR below the entry), optionally
raised as a trailing stop.

Works in long, persistent trends (crypto bull phases: 2020-21, late 2023-24).
Fails in ranges and in sharp reversals: the crossings come late and the many
false starts are paid in fees and small losses; the ADX filter cuts part of them.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

import numpy as np
import pandas as pd
from pydantic import Field, model_validator

from ksb.strategies import indicators as ind
from ksb.strategies.base import Bars, Grid, Strategy, StrategyParams, frame


class TrendParams(StrategyParams):
    fast: Annotated[int, Field(ge=2, le=200)] = 20
    slow: Annotated[int, Field(ge=5, le=400)] = 100
    adx_period: Annotated[int, Field(ge=5, le=50)] = 14
    adx_min: Annotated[float, Field(ge=0, le=60)] = 20.0
    atr_period: Annotated[int, Field(ge=5, le=100)] = 14
    stop_atr: Annotated[float, Field(gt=0, le=10)] = 3.0
    trail_atr: Annotated[float, Field(gt=0, le=20)] | None = None

    @model_validator(mode="after")
    def _check(self) -> TrendParams:
        if self.fast >= self.slow:
            raise ValueError("fast must be shorter than slow")
        return self


class TrendEmaAdx(Strategy[TrendParams]):
    kind = "ema_adx_trend"
    title = "Trend following EMA + ADX"
    Params = TrendParams
    GRID: ClassVar[Grid] = {
        ("fast", "slow"): [(10, 50), (20, 100), (50, 200)],
        "adx_min": [15.0, 20.0, 25.0],
        "stop_atr": [2.0, 3.0],
    }

    def lookback(self) -> int:
        return max(self.params.slow, self.params.adx_period * 3, self.params.atr_period)

    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        p = self.params
        bars = market.bars(symbol, self.timeframe)
        close = bars["close"]
        fast, slow = ind.ema(close, p.fast), ind.ema(close, p.slow)
        directional = ind.adx(bars, p.adx_period)
        atr = ind.atr(bars, p.atr_period)
        trend = (
            (fast > slow)
            & (directional["adx"] > p.adx_min)
            & (directional["plus_di"] > directional["minus_di"])
        )
        entry = trend & ~trend.shift(1, fill_value=False)
        trailing = None if p.trail_atr is None else p.trail_atr * atr / close * 100
        return frame(
            bars.index,
            price=close,
            entry=entry,
            exit=fast < slow,
            stop=close - p.stop_atr * atr,
            trailing_pct=trailing.where(np.isfinite(trailing)) if trailing is not None else None,
        )
