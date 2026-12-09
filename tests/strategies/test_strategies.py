"""Indicators and strategies: known values, no look-ahead, same signals live and in a backtest."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
import pytest

from ksb.config.settings import Settings, StrategySettings
from ksb.core.enums import Timeframe
from ksb.strategies import KINDS, build_strategy, configured_strategies
from ksb.strategies import indicators as ind
from ksb.strategies.base import SIGNAL_COLUMNS, Strategy

T0 = pd.Timestamp("2020-01-01", tz="UTC")
BASKET = ["BTC/USDC", "ETH/USDC", "SOL/USDC"]


def _walk(n: int, step: pd.Timedelta, seed: int, drift: float = 0.0) -> pd.DataFrame:
    """A random walk with trends and ranges, as OHLCV bars."""
    rng = np.random.default_rng(seed)
    returns = rng.normal(drift, 0.02, n) + 0.01 * np.sin(np.arange(n) / 40)
    close = 100 * np.exp(np.cumsum(returns))
    opened = np.concatenate([[100.0], close[:-1]])
    spread = np.abs(rng.normal(0, 0.01, n)) * close
    index = pd.DatetimeIndex([T0 + k * step for k in range(n)])
    return pd.DataFrame(
        {
            "open": opened,
            "high": np.maximum(opened, close) + spread,
            "low": np.minimum(opened, close) - spread,
            "close": close,
            "volume": rng.lognormal(10, 0.5, n),
        },
        index=index,
    )


class Market:
    """Bars by symbol and timeframe, optionally cut at a time (what live trading would have)."""

    def __init__(self, frames: dict[tuple[str, Timeframe], pd.DataFrame]) -> None:
        self.frames = frames

    def bars(self, symbol: str, timeframe: Timeframe) -> pd.DataFrame:
        return self.frames[(symbol, timeframe)]

    def until(self, moment: pd.Timestamp, keep: int) -> Market:
        """Only bars closed by ``moment``, and only the last ``keep`` of each series."""
        cut = {}
        for (symbol, timeframe), frame in self.frames.items():
            closed = frame[frame.index + pd.Timedelta(seconds=timeframe.seconds) <= moment]
            cut[(symbol, timeframe)] = closed.iloc[-keep:]
        return Market(cut)


def _market(n_days: int = 1500) -> Market:
    frames = {}
    for number, symbol in enumerate(BASKET):
        for timeframe in (Timeframe.H4, Timeframe.D1):
            step = pd.Timedelta(seconds=timeframe.seconds)
            n = n_days * 86_400 // timeframe.seconds
            frames[(symbol, timeframe)] = _walk(n, step, seed=10 * number + len(timeframe.value))
    return Market(frames)


STRATEGIES: list[tuple[str, Timeframe]] = [
    ("ema_adx_trend", Timeframe.H4),
    ("bollinger_rsi_reversion", Timeframe.H4),
    ("donchian_breakout", Timeframe.D1),
    ("mtf_momentum", Timeframe.H4),
    ("rs_rotation", Timeframe.D1),
]


# ---------------------------------------------------------------------- indicators


def test_rsi_and_atr_match_wilder_by_hand() -> None:
    close = pd.Series([10.0, 11.0, 10.5, 11.5, 12.0, 11.0])
    gains = [1.0, 0.0, 1.0, 0.5, 0.0]
    losses = [0.0, 0.5, 0.0, 0.0, 1.0]
    avg_gain, avg_loss = gains[0], losses[0]
    for gain, loss in zip(gains[1:], losses[1:], strict=True):
        avg_gain = avg_gain + (gain - avg_gain) / 3
        avg_loss = avg_loss + (loss - avg_loss) / 3
    expected = 100 - 100 / (1 + avg_gain / avg_loss)
    assert ind.rsi(close, 3).iloc[-1] == pytest.approx(expected)
    assert ind.rsi(pd.Series([1.0, 2, 3, 4, 5]), 2).iloc[-1] == 100.0  # no loss at all

    bars = pd.DataFrame({"high": [11.0, 12, 13], "low": [9.0, 10, 9], "close": [10.0, 11, 12]})
    assert ind.true_range(bars).tolist() == [2.0, 2.0, 4.0]


def test_bollinger_and_donchian() -> None:
    close = pd.Series([1.0, 2, 3, 4, 5])
    bands = ind.bollinger(close, 5, 2)
    assert bands["middle"].iloc[-1] == 3.0
    assert bands["upper"].iloc[-1] == pytest.approx(3 + 2 * np.sqrt(2))
    high = pd.Series([1.0, 5, 3, 4, 2])
    assert ind.highest(high, 3).tolist()[3:] == [5.0, 5.0]  # the current bar is excluded
    assert ind.lowest(high, 2).tolist()[2:] == [1.0, 3.0, 3.0]


def test_adx_is_high_in_a_steady_trend_and_low_in_a_range() -> None:
    n = 300
    up = pd.DataFrame(
        {"high": np.arange(n) + 1.5, "low": np.arange(n) + 0.5, "close": np.arange(n) + 1.0}
    )
    wave = np.sin(np.arange(n) / 2) * 5 + 100
    flat = pd.DataFrame({"high": wave + 1, "low": wave - 1, "close": wave})
    trend = ind.adx(up, 14).iloc[-1]
    assert trend["adx"] > 50 and trend["plus_di"] > trend["minus_di"]
    assert ind.adx(flat, 14)["adx"].iloc[-1] < 25


def test_a_longer_timeframe_is_known_only_once_its_bar_has_closed() -> None:
    days = pd.Series(
        [1.0, 2.0, 3.0], index=pd.DatetimeIndex([T0 + pd.Timedelta(days=k) for k in range(3)])
    )
    hours4 = pd.DatetimeIndex([T0 + pd.Timedelta(hours=4 * k) for k in range(15)])
    aligned = ind.known_at_close(days, Timeframe.D1, hours4, Timeframe.H4)

    # The 4h bars of day 0 do not know day 0 yet, except the last one, which closes with it.
    assert aligned.iloc[:5].isna().all()
    assert aligned.iloc[5] == 1.0  # 4h bar 20:00-24:00 closes when day 0 closes
    assert aligned.iloc[6:11].tolist() == [1.0] * 5
    assert aligned.iloc[11] == 2.0


# ---------------------------------------------------------------------- strategies


@pytest.mark.parametrize(("kind", "timeframe"), STRATEGIES)
def test_signals_have_the_contract_columns_and_entries_carry_a_stop(
    kind: str, timeframe: Timeframe
) -> None:
    market = _market()
    strategy = build_strategy(kind, {}, timeframe=timeframe, basket=BASKET)
    signals = strategy.signals("ETH/USDC", market)

    assert tuple(signals.columns) == SIGNAL_COLUMNS
    assert signals.index.equals(market.bars("ETH/USDC", timeframe).index)
    entries = signals[signals["entry"]]
    assert len(entries) > 0, "no entry on synthetic data: the test would prove nothing"
    assert (entries["stop"] < entries["price"]).all()
    assert not (signals["entry"] & signals["exit"]).any()


@pytest.mark.parametrize(("kind", "timeframe"), STRATEGIES)
def test_live_signals_from_recent_bars_equal_the_backtest_ones(
    kind: str, timeframe: Timeframe
) -> None:
    """At any bar, the history live trading loads gives the backtest's signal: no look-ahead."""
    market = _market()
    strategy = build_strategy(kind, {}, timeframe=timeframe, basket=BASKET)
    full = strategy.signals("SOL/USDC", market)
    keep = max(feed.warmup for feed in strategy.feeds("SOL/USDC"))
    step = pd.Timedelta(seconds=timeframe.seconds)
    checked = 0
    for moment in full.index[-120::7]:
        close = moment + step
        live = strategy.signals("SOL/USDC", market.until(close, keep)).iloc[-1]
        expected = full.loc[moment]
        assert live.name == moment
        assert bool(live["entry"]) == bool(expected["entry"])
        assert bool(live["exit"]) == bool(expected["exit"])
        assert live["stop"] == pytest.approx(expected["stop"], rel=1e-6, nan_ok=True)
        checked += 1
    assert checked > 10


def test_parameters_are_checked() -> None:
    with pytest.raises(ValueError, match="fast must be shorter"):
        build_strategy(
            "ema_adx_trend", {"fast": 50, "slow": 20}, timeframe=Timeframe.H4, basket=BASKET
        )
    with pytest.raises(ValueError, match="extra"):
        build_strategy("ema_adx_trend", {"fsat": 10}, timeframe=Timeframe.H4, basket=BASKET)
    with pytest.raises(ValueError, match="higher must be longer"):
        build_strategy("mtf_momentum", {}, timeframe=Timeframe.D1, basket=BASKET)
    with pytest.raises(ValueError, match="must be in the basket"):
        build_strategy("rs_rotation", {}, timeframe=Timeframe.D1, basket=["ETH/USDC", "SOL/USDC"])
    with pytest.raises(ValueError, match="unknown strategy kind"):
        build_strategy("magic", {}, timeframe=Timeframe.H4, basket=BASKET)


def test_strategies_come_from_the_settings_file() -> None:
    def strategy(**values: Any) -> StrategySettings:
        return StrategySettings.model_validate(values)

    settings = Settings(
        symbols=BASKET,
        strategies={
            "manual": strategy(enabled=True),
            "trend": strategy(
                kind="ema_adx_trend", timeframes=["4h"], params={"fast": 10, "slow": 50}
            ),
        },
    )
    built = configured_strategies(settings)

    assert list(built) == ["trend"]
    assert built["trend"].params.model_dump()["fast"] == 10
    bad = Settings(
        symbols=BASKET,
        strategies={"trend": strategy(kind="ema_adx_trend", timeframes=["4h"], params={"x": 1})},
    )
    with pytest.raises(ValueError, match="strategy trend"):
        configured_strategies(bad)
    with pytest.raises(ValueError, match="exactly one timeframe"):
        strategy(kind="ema_adx_trend", timeframes=["4h", "1d"])
    with pytest.raises(ValueError, match="at least 1h"):  # backtests execute on hourly bars
        strategy(kind="ema_adx_trend", timeframes=["15m"])
    with pytest.raises(ValueError, match="source internal"):
        strategy(kind="ema_adx_trend", timeframes=["4h"], sources=["tradingview"])
    with pytest.raises(ValueError, match="params need a kind"):
        strategy(params={"fast": 1})


def test_every_grid_point_is_a_valid_parameter_set() -> None:
    from itertools import product

    for kind, cls in KINDS.items():
        dimensions = list(cls.GRID.items())
        assert dimensions, f"{kind} has no research grid"
        for values in product(*(v for _, v in dimensions)):
            params: dict[str, Any] = {}
            for (names, _), value in zip(dimensions, values, strict=True):
                if isinstance(names, tuple):
                    params.update(zip(names, value, strict=True))
                else:
                    params[names] = value
            cls.Params.model_validate(params)


def test_every_kind_has_a_title_and_describes_itself() -> None:
    for kind, cls in KINDS.items():
        timeframe = Timeframe.H4 if kind != "rs_rotation" else Timeframe.D1
        strategy: Strategy[Any] = cls.build({}, timeframe=timeframe, basket=BASKET)
        assert strategy.kind == kind
        assert cls.title in strategy.describe()
