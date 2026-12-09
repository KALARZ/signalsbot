"""Multi-timeframe momentum: the longer timeframe sets the direction, the shorter the timing.

Logic: trade only while the daily momentum is positive (rate of change over
``trend_bars`` daily bars above zero). On the strategy's own timeframe, enter
when momentum restarts: the RSI crosses above ``trigger_rsi`` with the close
above its EMA. Out when the daily momentum turns negative, when the RSI falls
below ``exit_rsi``, or at the stop (a multiple of the ATR below the entry).

Works in trending markets with pullbacks: it buys the resumption of the move
instead of the breakout. Fails at turning points (the daily filter reacts a few
days late) and in flat markets, where momentum crosses back and forth.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

import pandas as pd
from pydantic import Field

from ksb.core.enums import Timeframe
from ksb.strategies import indicators as ind
from ksb.strategies.base import Bars, Feed, Grid, Strategy, StrategyParams, frame


class MomentumParams(StrategyParams):
    higher: Timeframe = Timeframe.D1
    trend_bars: Annotated[int, Field(ge=5, le=400)] = 60  # bars of the higher timeframe
    ema_period: Annotated[int, Field(ge=5, le=400)] = 50
    rsi_period: Annotated[int, Field(ge=2, le=50)] = 14
    trigger_rsi: Annotated[float, Field(gt=0, lt=100)] = 55.0
    exit_rsi: Annotated[float, Field(gt=0, lt=100)] = 40.0
    atr_period: Annotated[int, Field(ge=5, le=100)] = 14
    stop_atr: Annotated[float, Field(gt=0, le=10)] = 2.5


class MultiTimeframeMomentum(Strategy[MomentumParams]):
    kind = "mtf_momentum"
    title = "Momentum multi-timeframe"
    Params = MomentumParams
    GRID: ClassVar[Grid] = {
        "trend_bars": [30, 60, 90],
        "trigger_rsi": [50.0, 55.0, 60.0],
        "stop_atr": [2.0, 3.0],
    }

    def check(self) -> None:
        if self.params.higher.seconds <= self.timeframe.seconds:
            raise ValueError(f"{self.kind}: higher must be longer than {self.timeframe}")
        if self.params.exit_rsi >= self.params.trigger_rsi:
            raise ValueError(f"{self.kind}: exit_rsi must be below trigger_rsi")

    def lookback(self) -> int:
        p = self.params
        return max(p.ema_period, p.rsi_period * 3, p.atr_period)

    def feeds(self, symbol: str) -> list[Feed]:
        higher = Feed(symbol, self.params.higher, self.params.trend_bars + 1)
        return [*super().feeds(symbol), higher]

    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        p = self.params
        bars = market.bars(symbol, self.timeframe)
        close = bars["close"]
        daily = market.bars(symbol, p.higher)["close"]
        rising = ind.roc(daily, p.trend_bars) > 0
        trend = ind.known_at_close(rising.astype("float64"), p.higher, bars.index, self.timeframe)
        trend_up = trend == 1.0
        momentum = ind.rsi(close, p.rsi_period)
        restart = (momentum > p.trigger_rsi) & (momentum.shift(1) <= p.trigger_rsi)
        atr = ind.atr(bars, p.atr_period)
        return frame(
            bars.index,
            price=close,
            entry=trend_up & restart & (close > ind.ema(close, p.ema_period)),
            exit=(trend == 0.0) | (momentum < p.exit_rsi),
            stop=close - p.stop_atr * atr,
        )
