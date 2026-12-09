"""Walk-forward analysis: windows, robust choice, stitching, no look-ahead, verdicts."""

from __future__ import annotations

from itertools import pairwise
from types import SimpleNamespace
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import pytest

from ksb.config.settings import Settings
from ksb.core.enums import Timeframe
from ksb.research.backtest import Costs, ExecutionPath, Rules
from ksb.research.metrics import Metrics
from ksb.research.walkforward import (
    POOR_SCORE,
    WalkForward,
    choose,
    grid_candidates,
    judge,
    make_windows,
    pick_portfolio,
    rank,
    stitch,
    walk_forward,
)
from ksb.strategies.base import Bars, Grid, Strategy, StrategyParams, frame
from ksb.strategies.breakout import BreakoutDonchianVolume

UTC = "UTC"
BTC = "BTC/USDC"
START = pd.Timestamp("2020-01-01", tz=UTC)
COSTS = Costs(fee=0.001, half_spread=0.0005, slippage=0.0005, stop_slippage=0.002)


# ---------------------------------------------------------------------- windows


def test_windows_roll_forward_by_the_out_of_sample_length() -> None:
    start = pd.Timestamp("2018-01-01", tz=UTC)
    end = pd.Timestamp("2026-12-08", tz=UTC)
    windows = make_windows(start, end, 24, 6)
    assert len(windows) == 14
    assert windows[0].out_start == pd.Timestamp("2020-01-01", tz=UTC)
    assert windows[-1].out_start == pd.Timestamp("2026-07-01", tz=UTC)
    assert windows[-1].out_end == end  # the last one is shorter
    for window in windows:
        assert window.out_start == window.in_start + pd.DateOffset(months=24)
    for before, after in pairwise(windows):
        assert after.out_start == before.out_end  # out-of-sample periods follow one another
        assert after.in_start == before.in_start + pd.DateOffset(months=6)


def test_a_tail_shorter_than_four_weeks_is_left_out() -> None:
    windows = make_windows(
        pd.Timestamp("2018-01-01", tz=UTC), pd.Timestamp("2020-07-20", tz=UTC), 24, 6
    )
    assert [(w.out_start, w.out_end) for w in windows] == [
        (pd.Timestamp("2020-01-01", tz=UTC), pd.Timestamp("2020-07-01", tz=UTC))
    ]


# ---------------------------------------------------------------------- grid and choice


def test_grid_points_take_the_values_of_a_tuple_together() -> None:
    candidates = grid_candidates(BreakoutDonchianVolume.GRID)
    assert len(candidates) == 3 * 3 * 2
    assert len({c.coords for c in candidates}) == len(candidates)
    pairs = {(c.params["entry_period"], c.params["exit_period"]) for c in candidates}
    assert pairs == {(20, 10), (40, 20), (55, 20)}


def test_the_choice_is_a_good_point_among_good_points_not_a_lone_peak() -> None:
    candidates = grid_candidates({"x": [1, 2, 3, 4, 5]})
    index, robust = choose([0.0, 3.0, 0.0, 1.0, 1.1], candidates, previous=None)
    assert candidates[index].params == {"x": 5}
    assert robust == pytest.approx(1.0)  # its own 1.1, its neighbour 1.0


def test_in_two_dimensions_the_neighbours_are_one_step_along_each_axis() -> None:
    candidates = grid_candidates({"a": [1, 2, 3], "b": [10, 20]})
    scores = {(1, 10): 2.0, (2, 10): 0.0, (3, 10): 1.2, (1, 20): 0.0, (2, 20): 1.0, (3, 20): 1.2}
    values = [scores[(c.params["a"], c.params["b"])] for c in candidates]
    index, robust = choose(values, candidates, previous=None)
    # The corner peak 2.0 has only poor neighbours; (3, 20) has 1.0 and 1.2 around it.
    assert candidates[index].params == {"a": 3, "b": 20}
    assert robust == pytest.approx(1.1)


def test_when_nothing_can_be_judged_the_last_choice_stays() -> None:
    candidates = grid_candidates({"a": [1, 2, 3], "b": [10, 20]})
    poor = [POOR_SCORE] * len(candidates)
    assert choose(poor, candidates, previous=4) == (4, POOR_SCORE)
    first, _ = choose(poor, candidates, previous=None)
    assert candidates[first].params["a"] == 2  # the middle of the grid


def test_stitching_takes_each_period_from_its_own_signals() -> None:
    index = pd.date_range("2021-01-01", periods=10, freq="4h", tz=UTC)

    def signals(price: float) -> dict[str, pd.DataFrame]:
        return {BTC: pd.DataFrame({"price": price, "entry": False, "exit": False}, index=index)}

    periods = [(index[2], index[5]), (index[5], index[8])]
    stitched = stitch([signals(1.0), signals(2.0)], periods, Timeframe.H4)[BTC]
    # A bar counts in the period its close falls in: bar k closes at index[k + 1].
    assert list(stitched.index) == list(index[1:7])
    assert stitched["price"].tolist() == [1.0, 1.0, 1.0, 2.0, 2.0, 2.0]


# ---------------------------------------------------------------------- whole analysis


class ToyParams(StrategyParams):
    period: int = 20
    stop_pct: float = 5.0


class Toy(Strategy[ToyParams]):
    """Long above a moving average, out below it."""

    kind = "toy"
    title = "Toy"
    Params = ToyParams
    GRID: ClassVar[Grid] = {"period": [10, 20, 40], "stop_pct": [3.0, 6.0]}

    def lookback(self) -> int:
        return self.params.period

    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        bars = market.bars(symbol, self.timeframe)
        close = bars["close"]
        mean = close.rolling(self.params.period).mean()
        above = close > mean
        return frame(
            bars.index,
            price=close,
            entry=above & ~above.shift(1, fill_value=False),
            exit=close < mean,
            stop=close * (1 - self.params.stop_pct / 100),
        )


class Market:
    def __init__(self, hourly: pd.DataFrame) -> None:
        aggregated = hourly.resample("4h", label="left", closed="left").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
        )
        self.frames = {Timeframe.H1: hourly, Timeframe.H4: aggregated.dropna()}

    def bars(self, symbol: str, timeframe: Timeframe) -> pd.DataFrame:
        return self.frames[timeframe]


def _hourly(days: int, seed: int = 7) -> pd.DataFrame:
    n = days * 24
    rng = np.random.default_rng(seed)
    returns = rng.normal(0.0, 0.006, n) + 0.002 * np.sin(np.arange(n) / 300)
    close = 100 * np.exp(np.cumsum(returns))
    opened = np.concatenate([[100.0], close[:-1]])
    wick = np.abs(rng.normal(0, 0.002, n)) * close
    return pd.DataFrame(
        {
            "open": opened,
            "high": np.maximum(opened, close) + wick,
            "low": np.minimum(opened, close) - wick,
            "close": close,
            "volume": 1.0,
        },
        index=pd.date_range(START, periods=n, freq="1h"),
    )


def _analysis(hourly: pd.DataFrame) -> WalkForward:
    market = Market(hourly)
    path = ExecutionPath.build({BTC: hourly}, Timeframe.H1)
    end = hourly.index[-1] + pd.Timedelta(hours=1)
    return walk_forward(
        "toy",
        Toy,
        timeframe=Timeframe.H4,
        basket=[BTC],
        market=market,
        path=path,
        windows=make_windows(START, end, 12, 6),
        rules=Rules.from_settings(Settings(symbols=[BTC])),
        costs=COSTS,
        initial=10_000.0,
        min_trades=30,
    )


@pytest.fixture(scope="module")
def hourly() -> pd.DataFrame:
    return _hourly(days=900)


@pytest.fixture(scope="module")
def analysis(hourly: pd.DataFrame) -> WalkForward:
    return _analysis(hourly)


def test_out_of_sample_trades_follow_the_parameters_chosen_before_each_window(
    analysis: WalkForward, hourly: pd.DataFrame
) -> None:
    windows = [choice.window for choice in analysis.windows]
    assert len(windows) == 3
    assert windows[0].out_start == pd.Timestamp("2021-01-01", tz=UTC)
    trades = analysis.oos.trades_frame()
    assert len(trades) > 0
    assert trades["entry_time"].min() >= windows[0].out_start
    assert analysis.oos.equity.index[0] == windows[0].out_start
    stitched = analysis.streams[0].signals
    market = Market(hourly)
    step = pd.Timedelta(hours=4)
    for choice in analysis.windows:
        expected = Toy.build(choice.chosen.params, timeframe=Timeframe.H4, basket=[BTC]).signals(
            BTC, market
        )
        closes = expected.index + step
        w = choice.window
        expected = expected[(closes >= w.out_start) & (closes < w.out_end)]
        got = stitched[(stitched.index + step >= w.out_start) & (stitched.index + step < w.out_end)]
        pd.testing.assert_frame_equal(got, expected)
        assert choice.out_sample is not None


def test_a_choice_never_reads_the_data_after_its_window(
    analysis: WalkForward, hourly: pd.DataFrame
) -> None:
    first = analysis.windows[0].window
    changed = hourly.copy()
    after = changed.index >= first.out_start
    noise = np.random.default_rng(99).uniform(0.5, 1.5, after.sum())
    for column in ("open", "high", "low", "close"):
        changed.loc[after, column] = changed.loc[after, column] * noise
    other = _analysis(changed)
    before, again = analysis.windows[0], other.windows[0]
    assert again.chosen == before.chosen
    assert again.score == before.score
    assert again.in_sample.sharpe == before.in_sample.sharpe
    assert again.in_sample.roi == before.in_sample.roi
    assert other.oos_metrics.roi != analysis.oos_metrics.roi  # the change did reach the data
    # Control: changing the in-sample months does change the score.
    inside = (hourly.index >= first.in_start) & (hourly.index < first.out_start)
    shaken = hourly.copy()
    shaken.loc[inside, "close"] = shaken.loc[inside, "close"] * noise[: inside.sum()]
    assert _analysis(shaken).windows[0].score != before.score


def test_the_figures_of_the_analysis_hang_together(analysis: WalkForward) -> None:
    oos = analysis.oos_metrics
    assert oos.trades == len(analysis.oos.trades)
    assert sum(c.out_sample.trades for c in analysis.windows if c.out_sample) == oos.trades
    assert 0.0 <= analysis.stability <= 1.0
    assert analysis.candidates == 6
    assert analysis.current.params.keys() == {"period", "stop_pct"}
    assert analysis.strategy.params.model_dump() == {**analysis.current.params}
    assert analysis.verdict.quality in {"buona", "discreta", "mediocre", "scartata"}


# ---------------------------------------------------------------------- verdicts


def _metrics(**values: Any) -> Metrics:
    base: dict[str, Any] = {
        "start": START,
        "end": START + pd.Timedelta(days=365),
        "days": 365.0,
        "roi": 0.2,
        "cagr": 0.2,
        "sharpe": 1.2,
        "sortino": 1.6,
        "max_drawdown": 0.1,
        "calmar": 2.0,
        "profit_factor": 1.5,
        "win_rate": 0.45,
        "trades": 100,
        "exposure": 0.2,
        "avg_trade": 0.01,
        "avg_r": 0.2,
        "avg_days_held": 3.0,
    }
    return Metrics(**{**base, **values})


def test_too_few_trades_losses_and_collapses_are_discarded() -> None:
    few = judge(_metrics(trades=12), {"sharpe": 1.0}, min_trades=30)
    assert not few.kept
    assert few.reasons == ["troppo pochi trade out-of-sample (12, minimo 30)"]
    losing = judge(_metrics(roi=-0.1, sharpe=-0.3), {"sharpe": 1.0}, min_trades=30)
    assert losing.reasons == ["in perdita out-of-sample"]
    collapsed = judge(_metrics(sharpe=0.5), {"sharpe": 2.0}, min_trades=30)
    assert collapsed.quality == "scartata"
    assert collapsed.reasons == ["crolla out-of-sample: Sharpe da 2.00 in-sample a 0.50"]


def test_kept_strategies_are_graded_honestly() -> None:
    assert judge(_metrics(), {"sharpe": 1.5}, min_trades=30).quality == "buona"
    assert judge(_metrics(sharpe=0.8, calmar=0.3), {"sharpe": 1}, min_trades=30).quality == (
        "discreta"
    )
    mediocre = judge(_metrics(sharpe=0.35, calmar=0.1), {"sharpe": 0.5}, min_trades=30)
    assert (mediocre.kept, mediocre.quality) == (True, "mediocre")


def _result(name: str, sharpe: float, calmar: float, stability: float, kept: bool) -> Any:
    return SimpleNamespace(
        name=name,
        oos_metrics=SimpleNamespace(sharpe=sharpe, calmar=calmar),
        stability=stability,
        verdict=SimpleNamespace(kept=kept),
    )


def test_ranking_puts_kept_strategies_first_by_their_mean_rank() -> None:
    results = [
        _result("discarded", 2.0, 3.0, 0.9, kept=False),
        _result("steady", 1.0, 1.0, 0.8, kept=True),
        _result("sharp", 1.4, 0.9, 0.6, kept=True),
        _result("weak", 0.4, 0.2, 0.5, kept=True),
    ]
    assert [r.name for r in rank(results)] == ["steady", "sharp", "weak", "discarded"]


def test_the_portfolio_leaves_out_a_strategy_too_close_to_one_already_in() -> None:
    ranked = [
        _result("a", 1.2, 1.0, 0.8, kept=True),
        _result("b", 1.1, 1.0, 0.8, kept=True),
        _result("c", 0.9, 1.0, 0.8, kept=True),
        _result("d", 0.9, 1.0, 0.8, kept=False),
    ]
    names = ["a", "b", "c", "d"]
    correlation = pd.DataFrame(
        [[1.0, 0.85, 0.2, 0.0], [0.85, 1.0, 0.3, 0.0], [0.2, 0.3, 1.0, 0.0], [0.0] * 3 + [1.0]],
        index=names,
        columns=names,
    )
    chosen = pick_portfolio(ranked, correlation, max_correlation=0.7)
    assert [r.name for r in chosen] == ["a", "c"]
