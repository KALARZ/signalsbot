"""Performance figures on series whose answers are known."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from ksb.research import metrics

T0 = pd.Timestamp("2024-01-01", tz="UTC")


def _hourly(values: list[float]) -> pd.Series:
    index = pd.DatetimeIndex([T0 + pd.Timedelta(hours=k) for k in range(len(values))])
    return pd.Series(values, index=index, dtype="float64")


def _trades(pnls: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "entry_time": [T0] * len(pnls),
            "exit_time": [T0 + pd.Timedelta(days=2)] * len(pnls),
            "pnl": pnls,
            "return": [p / 1000 for p in pnls],
            "r": [p / 100 for p in pnls],
        }
    )


def test_growth_drawdown_and_trade_figures() -> None:
    # One year of hourly equity: up 21%, with a dip of 25% from 120 to 90 on the way.
    hours = 365 * 24
    path = np.concatenate(
        [
            np.linspace(100, 120, hours // 3),
            np.linspace(120, 90, hours // 3),
            np.linspace(90, 121, hours - 2 * (hours // 3) + 1),
        ]
    )
    equity = _hourly(path.tolist())
    exposure = pd.Series(0.25, index=equity.index)
    result = metrics.compute(equity, _trades([300, -100, 200, -100]), exposure)

    assert result.roi == pytest.approx(0.21)
    assert result.cagr == pytest.approx(0.21, abs=0.002)
    assert result.max_drawdown == pytest.approx(0.25)
    assert result.calmar == pytest.approx(result.cagr / 0.25)
    assert result.profit_factor == pytest.approx(500 / 200)
    assert result.win_rate == 0.5
    assert result.trades == 4
    assert result.exposure == 0.25
    assert result.avg_days_held == 2.0
    assert result.sharpe > 0 and result.sortino > result.sharpe


def test_sharpe_is_mean_over_deviation_of_daily_returns_annualized() -> None:
    days = 200
    returns = np.where(np.arange(days) % 2 == 0, 0.02, -0.01)
    daily = 100 * np.cumprod(1 + np.concatenate([[0.0], returns]))
    index = pd.DatetimeIndex([T0 + pd.Timedelta(days=k) for k in range(days + 1)])
    equity = pd.Series(daily, index=index)
    result = metrics.compute(equity, _trades([]), pd.Series(0.0, index=index))

    expected = returns.mean() / returns.std(ddof=1) * math.sqrt(365)
    assert result.sharpe == pytest.approx(expected)
    assert result.trades == 0 and math.isnan(result.profit_factor)


def test_a_period_is_measured_on_its_own_part_of_the_curve() -> None:
    equity = _hourly([100.0] * 48 + [50.0] * 48 + [100.0] * 48)
    exposure = pd.Series(0.0, index=equity.index)
    second_half = metrics.compute(equity, _trades([]), exposure, start=T0 + pd.Timedelta(hours=60))

    assert second_half.roi == pytest.approx(1.0)  # from 50 to 100
    assert second_half.max_drawdown == 0.0
