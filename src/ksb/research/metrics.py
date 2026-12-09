"""Performance figures of a backtest, over a period.

Returns are daily (the equity at 00:00 UTC each day); crypto trades every day,
so annualized figures use 365 days. The risk-free rate is taken as zero (cash
idle in USDC earns nothing on the exchange).

- ROI: total return over the period; CAGR: the same, compounded per year;
- Sharpe: mean daily return / standard deviation, times sqrt(365);
- Sortino: as Sharpe, with the downside deviation (losses only);
- max drawdown: deepest fall from a peak, on the hourly equity (worse than on
  daily closes, and closer to what the kill switch sees);
- Calmar: CAGR / max drawdown;
- profit factor: gross gains / gross losses of the closed trades; win rate:
  share of trades closed with a gain (fees included);
- exposure: average share of the equity invested in positions.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

from ksb.research.backtest import BacktestResult

DAYS_PER_YEAR = 365.0


@dataclass(frozen=True, slots=True)
class Metrics:
    start: pd.Timestamp
    end: pd.Timestamp
    days: float
    roi: float
    cagr: float
    sharpe: float
    sortino: float
    max_drawdown: float  # positive fraction: 0.2 = -20%
    calmar: float
    profit_factor: float
    win_rate: float
    trades: int
    exposure: float
    avg_trade: float  # average return per trade, on its cost
    avg_r: float  # average result in multiples of the risk taken
    avg_days_held: float

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def daily_returns(equity: pd.Series) -> pd.Series:
    daily = equity.resample("1D").last().dropna()
    return daily.pct_change().dropna()


def max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    peaks = equity.cummax()
    return float((1 - equity / peaks).max())


def _ratio(numerator: float, denominator: float) -> float:
    if denominator <= 0 or math.isnan(denominator):
        return math.nan if numerator == 0 else math.copysign(math.inf, numerator)
    return numerator / denominator


def compute(
    equity: pd.Series,
    trades: pd.DataFrame,
    exposure: pd.Series,
    *,
    start: pd.Timestamp | None = None,
    end: pd.Timestamp | None = None,
) -> Metrics:
    """Figures over [start, end): equity rebased at the period's first value.

    Trades count in the period they are opened in.
    """
    if start is not None:
        equity, exposure = equity[equity.index >= start], exposure[exposure.index >= start]
        if not trades.empty:
            trades = trades[trades["entry_time"] >= start]
    if end is not None:
        equity, exposure = equity[equity.index < end], exposure[exposure.index < end]
        if not trades.empty:
            trades = trades[trades["entry_time"] < end]
    first, last = equity.index[0], equity.index[-1]
    days = max((last - first).total_seconds() / 86_400, 1.0)
    roi = float(equity.iloc[-1] / equity.iloc[0] - 1)
    cagr = (1 + roi) ** (DAYS_PER_YEAR / days) - 1 if roi > -1 else -1.0
    returns = daily_returns(equity)
    mean = float(returns.mean()) if len(returns) else 0.0
    std = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    downside = (
        float(np.sqrt((np.minimum(returns.to_numpy(), 0.0) ** 2).mean())) if len(returns) else 0.0
    )
    sharpe = _ratio(mean, std) * math.sqrt(DAYS_PER_YEAR) if std > 0 else 0.0
    sortino = _ratio(mean, downside) * math.sqrt(DAYS_PER_YEAR) if downside > 0 else 0.0
    drawdown = max_drawdown(equity)
    calmar = cagr / drawdown if drawdown > 0 else 0.0
    count = len(trades)
    if count:
        gains = float(trades.loc[trades["pnl"] > 0, "pnl"].sum())
        losses = float(-trades.loc[trades["pnl"] < 0, "pnl"].sum())
        profit_factor = gains / losses if losses > 0 else math.inf
        win_rate = float((trades["pnl"] > 0).mean())
        avg_trade = float(trades["return"].mean())
        avg_r = float(trades["r"].mean())
        held = (trades["exit_time"] - trades["entry_time"]).dt.total_seconds() / 86_400
        avg_days = float(held.mean())
    else:
        profit_factor = win_rate = avg_trade = avg_r = avg_days = math.nan
    return Metrics(
        start=first,
        end=last,
        days=days,
        roi=roi,
        cagr=cagr,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown=drawdown,
        calmar=calmar,
        profit_factor=profit_factor,
        win_rate=win_rate,
        trades=count,
        exposure=float(exposure.mean()) if len(exposure) else 0.0,
        avg_trade=avg_trade,
        avg_r=avg_r,
        avg_days_held=avg_days,
    )


def of_result(
    result: BacktestResult, *, start: pd.Timestamp | None = None, end: pd.Timestamp | None = None
) -> Metrics:
    return compute(result.equity, result.trades_frame(), result.exposure, start=start, end=end)
