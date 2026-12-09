"""Relative strength rotation with a market regime filter (proposed for this market).

Why for crypto: the coins move together (one market factor, led by BTC) but at
very different speeds, and the winners of the last weeks tend to keep leading
for a while (cross-sectional momentum, documented for crypto by Liu, Tsyvinski
and Wu, "Common Risk Factors in Cryptocurrency", 2022). Bear markets are long
and deep (-75% or worse for the basket), and a long-only bot can only avoid
them by staying in stablecoins: BTC under its 200-day average marks that regime.

Logic, on daily bars: rank the basket by return over ``lookback_bars``; hold
the best ``top`` coins with a positive return, only while BTC closes above its
``regime_period`` average. Out when a coin drops below rank ``exit_rank`` (a
margin that avoids swapping back and forth), when its return turns negative,
when the regime turns off, or at the stop.

Works in bull phases with a clear leadership (alt seasons, 2020-21, 2024).
Fails in fast regime changes (it exits only at the daily close, after the first
drop), and when leadership rotates every few days: it buys late and sells low.
"""

from __future__ import annotations

from typing import Annotated, ClassVar

import pandas as pd
from pydantic import Field, model_validator

from ksb.strategies import indicators as ind
from ksb.strategies.base import Bars, Feed, Grid, Strategy, StrategyParams, frame


class RotationParams(StrategyParams):
    lookback_bars: Annotated[int, Field(ge=5, le=365)] = 60
    top: Annotated[int, Field(ge=1, le=10)] = 2
    exit_rank: Annotated[int, Field(ge=1, le=20)] | None = None  # default: top + 1
    regime_coin: Annotated[str, Field(pattern=r"^[A-Z0-9]{2,15}$")] = "BTC"
    regime_period: Annotated[int, Field(ge=10, le=400)] = 200
    atr_period: Annotated[int, Field(ge=5, le=100)] = 14
    stop_atr: Annotated[float, Field(gt=0, le=10)] = 3.0

    @model_validator(mode="after")
    def _check(self) -> RotationParams:
        if self.exit_rank is not None and self.exit_rank < self.top:
            raise ValueError("exit_rank must not be below top")
        return self


class RelativeStrengthRotation(Strategy[RotationParams]):
    kind = "rs_rotation"
    title = "Rotazione per forza relativa con filtro BTC"
    Params = RotationParams
    GRID: ClassVar[Grid] = {
        "lookback_bars": [30, 60, 90],
        "top": [2, 3],
        "stop_atr": [2.0, 3.0],
    }

    def check(self) -> None:
        if self.regime_symbol not in self.basket:
            raise ValueError(f"{self.kind}: {self.params.regime_coin} must be in the basket")
        if self.params.top > len(self.basket):
            raise ValueError(f"{self.kind}: top is larger than the basket")

    @property
    def regime_symbol(self) -> str:
        quote = self.basket[0].split("/")[1] if self.basket else ""
        return f"{self.params.regime_coin}/{quote}"

    @property
    def exit_rank(self) -> int:
        return self.params.exit_rank or self.params.top + 1

    def lookback(self) -> int:
        p = self.params
        return max(p.lookback_bars + 1, p.regime_period, p.atr_period)

    def feeds(self, symbol: str) -> list[Feed]:
        others = [Feed(s, self.timeframe, self.lookback()) for s in self.basket if s != symbol]
        return [*super().feeds(symbol), *others]

    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        p = self.params
        bars = market.bars(symbol, self.timeframe)
        closes = pd.concat(
            {s: market.bars(s, self.timeframe)["close"] for s in self.basket}, axis=1
        ).sort_index()
        score = ind.roc(closes, p.lookback_bars)
        rank = score.rank(axis=1, ascending=False, method="first")
        regime_close = closes[self.regime_symbol]
        risk_on = regime_close > ind.sma(regime_close, p.regime_period)
        mine, strength = rank[symbol], score[symbol]
        entry = risk_on & (mine <= p.top) & (strength > 0)
        exit_ = ~risk_on | (mine > self.exit_rank) | (strength <= 0) | strength.isna()
        atr = ind.atr(bars, p.atr_period)
        return frame(
            bars.index,
            price=bars["close"],
            entry=entry.reindex(bars.index),
            exit=exit_.reindex(bars.index),
            stop=bars["close"] - p.stop_atr * atr,
        )
