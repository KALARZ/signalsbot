"""What a strategy of the bot is, for the backtests and for live trading alike.

A strategy turns closed bars into one row of instructions per bar, computed
only from that bar and the ones before it (``Strategy.signals``):

- ``price``: the close of the bar, the signal's reference price;
- ``entry``: open a long position at the close of this bar, if none is open;
- ``exit``: close the open position at the close of this bar;
- ``stop``: the stop loss of an entry (required for an entry), as a price;
- ``take_profit`` and ``trailing_pct``: optional, NaN when not used.

The same rows drive the backtest and the live engine: live, the engine reads
the row of the bar that has just closed and sends the corresponding signal
(source ``internal``); in a backtest the order executes at the next bar's open.
Positions are sized by the Risk Manager from the stop, never by the strategy.

Parameters come from the settings file (``strategies.<name>.params``) and are
checked by each strategy's ``Params`` model: an unknown key is an error.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Generic, Protocol, TypeVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from ksb.core.enums import Timeframe

SIGNAL_COLUMNS = ("price", "entry", "exit", "stop", "take_profit", "trailing_pct")
#: History loaded before a live signal: enough for every indicator to forget its start.
WARMUP_FACTOR = 5
MIN_WARMUP_BARS = 300
#: Grid of a research run: parameter name (or names moving together) -> values to try.
Grid = Mapping[str | tuple[str, ...], Sequence[Any]]


class StrategyParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


P = TypeVar("P", bound=StrategyParams)


@dataclass(frozen=True, slots=True)
class Feed:
    """A series of bars a strategy reads: symbol, timeframe, bars needed for a stable value."""

    symbol: str
    timeframe: Timeframe
    lookback: int

    @property
    def warmup(self) -> int:
        return max(self.lookback * WARMUP_FACTOR, MIN_WARMUP_BARS)


class Bars(Protocol):
    """Closed bars by symbol and timeframe: frames with open, high, low, close, volume."""

    def bars(self, symbol: str, timeframe: Timeframe) -> pd.DataFrame: ...


class Strategy(ABC, Generic[P]):
    kind: ClassVar[str]
    title: ClassVar[str]  # Italian name for reports and Telegram
    Params: ClassVar[type[StrategyParams]]
    #: Values tried by the walk-forward analysis (docs/STRATEGIES.md).
    GRID: ClassVar[Grid] = {}

    def __init__(self, params: P, *, timeframe: Timeframe, basket: Sequence[str]) -> None:
        if not isinstance(params, self.Params):
            raise TypeError(f"{self.kind}: parameters of the wrong strategy")
        self.params: P = params
        self.timeframe = timeframe
        self.basket = tuple(basket)
        self.check()

    @classmethod
    def build(
        cls, raw: Mapping[str, Any], *, timeframe: Timeframe, basket: Sequence[str]
    ) -> Strategy[Any]:
        params = cls.Params.model_validate(dict(raw))
        return cls(params, timeframe=timeframe, basket=basket)  # type: ignore[arg-type]

    def check(self) -> None:
        """Raise ``ValueError`` when the parameters do not fit the timeframe or the basket."""

    @abstractmethod
    def lookback(self) -> int:
        """Bars of the strategy's own timeframe its longest indicator needs."""

    def feeds(self, symbol: str) -> list[Feed]:
        """The series ``signals`` reads for ``symbol``: its own bars first."""
        return [Feed(symbol, self.timeframe, self.lookback())]

    @property
    def max_bars(self) -> int | None:
        """Longest holding, in bars of the strategy's timeframe; None: no limit."""
        value = getattr(self.params, "max_bars", None)
        return int(value) if value else None

    @abstractmethod
    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        """One row per bar of ``symbol`` (index: opening time), columns ``SIGNAL_COLUMNS``."""

    def describe(self) -> str:
        values = ", ".join(f"{k}={v}" for k, v in self.params.model_dump().items())
        return f"{self.title} [{self.timeframe}] ({values})"


def frame(
    index: pd.Index,
    *,
    price: pd.Series,
    entry: pd.Series,
    exit: pd.Series,
    stop: pd.Series,
    take_profit: pd.Series | None = None,
    trailing_pct: pd.Series | float | None = None,
) -> pd.DataFrame:
    """The signal frame: booleans without NaN; no entry without a stop below the close."""
    nan = pd.Series(np.nan, index=index)
    out = pd.DataFrame(
        {
            "price": price.astype("float64"),
            "entry": entry.fillna(False).astype(bool),
            "exit": exit.fillna(False).astype(bool),
            "stop": stop.astype("float64"),
            "take_profit": nan if take_profit is None else take_profit.astype("float64"),
            "trailing_pct": nan if trailing_pct is None else trailing_pct,
        },
        index=index,
    )
    out["trailing_pct"] = out["trailing_pct"].astype("float64")
    out["entry"] &= out["stop"].notna() & (out["stop"] > 0) & (out["stop"] < out["price"])
    return out
