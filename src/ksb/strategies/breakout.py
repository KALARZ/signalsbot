"""Breakout: Donchian channel with volume confirmation (in the style of the Turtles).

Logic: buy when the close breaks above the highest high of the last
``entry_period`` bars and the bar's volume is well above its recent average (a
breakout with participation, not a thin print). Out when the close falls below
the lowest low of the last ``exit_period`` bars, or at the stop (a multiple of
the ATR below the entry).

Works when volatility expands out of a range into a trend: the first leg of a
bull phase is caught early. Fails in choppy ranges where breakouts reverse
(false breakouts): many small losses, made up only by the rare long trend.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

import pandas as pd
from pydantic import Field, model_validator

from ksb.strategies import indicators as ind
from ksb.strategies.base import Bars, Grid, Strategy, StrategyParams, frame


class BreakoutParams(StrategyParams):
    entry_period: Annotated[int, Field(ge=5, le=200)] = 20
    exit_period: Annotated[int, Field(ge=2, le=200)] = 10
    volume_period: Annotated[int, Field(ge=5, le=200)] = 20
    volume_mult: Annotated[float, Field(ge=0, le=10)] = 1.5
    atr_period: Annotated[int, Field(ge=5, le=100)] = 20
    stop_atr: Annotated[float, Field(gt=0, le=10)] = 2.0

    @model_validator(mode="after")
    def _check(self) -> BreakoutParams:
        if self.exit_period > self.entry_period:
            raise ValueError("exit_period must not exceed entry_period")
        return self


class BreakoutDonchianVolume(Strategy[BreakoutParams]):
    kind = "donchian_breakout"
    title = "Breakout Donchian + volumi"
    Params = BreakoutParams
    GRID: ClassVar[Grid] = {
        ("entry_period", "exit_period"): [(20, 10), (40, 20), (55, 20)],
        "volume_mult": [1.0, 1.5, 2.0],
        "stop_atr": [2.0, 3.0],
    }

    def lookback(self) -> int:
        p = self.params
        return max(p.entry_period, p.volume_period, p.atr_period) + 1

    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        p = self.params
        bars = market.bars(symbol, self.timeframe)
        close, volume = bars["close"], bars["volume"]
        upper = ind.highest(bars["high"], p.entry_period)
        lower = ind.lowest(bars["low"], p.exit_period)
        average_volume = ind.sma(volume, p.volume_period).shift(1)
        atr = ind.atr(bars, p.atr_period)
        return frame(
            bars.index,
            price=close,
            entry=(close > upper) & (volume > p.volume_mult * average_volume),
            exit=close < lower,
            stop=close - p.stop_atr * atr,
        )
