"""The research run of ``ksb walkforward``: every configured strategy, ranked, combined.

Reads only the candle cache (``ksb data download`` fills it): no keys, no database.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ksb.config.settings import Settings, StrategySettings
from ksb.core.enums import Timeframe
from ksb.research import metrics
from ksb.research import walkforward as wf
from ksb.research.backtest import BacktestResult, Costs, ExecutionPath, Rules
from ksb.research.data import CandleCache, HistoricalBars
from ksb.research.metrics import Metrics
from ksb.strategies import KINDS

EXECUTION_TIMEFRAME = Timeframe.H1
#: Two strategies whose daily out-of-sample returns correlate more do not both join.
MAX_CORRELATION = 0.7
#: Combinations are tried among the best kept strategies only: 2**6 - 1 = 63 at most.
MAX_COMBINED = 6
#: The benchmarks' trend filter: BTC held only above its 200-day average.
TREND_FILTER_DAYS = 200
BTC = "BTC"


@dataclass(slots=True)
class Benchmark:
    name: str
    equity: pd.Series
    metrics: Metrics


@dataclass(slots=True)
class Study:
    settings: Settings
    quote: str | None  # quote of the history read (None: the traded pairs)
    symbols: list[str]
    windows: list[wf.Window]
    start: pd.Timestamp  # first out-of-sample day
    end: pd.Timestamp  # end of the data
    costs: Costs
    initial: float
    ranked: list[wf.WalkForward]
    correlation: pd.DataFrame
    members: list[wf.WalkForward]
    portfolio: BacktestResult | None
    portfolio_metrics: Metrics | None
    #: Every combination of the kept strategies (names in rank order), alone ones included,
    #: on one account under every limit of the bot.
    combinations: dict[tuple[str, ...], BacktestResult]
    benchmarks: list[Benchmark]

    def alone(self, name: str) -> BacktestResult | None:
        return self.combinations.get((name,))


def research_strategies(
    settings: Settings, names: Sequence[str] | None = None
) -> dict[str, StrategySettings]:
    """The bot's own strategies of the settings, enabled or not (``names``: only those)."""
    own = {n: s for n, s in settings.strategies.items() if s.kind is not None}
    if names:
        unknown = sorted(set(names) - set(own))
        if unknown:
            raise ValueError(
                f"strategie sconosciute o senza kind: {', '.join(unknown)} "
                f"(disponibili: {', '.join(sorted(own)) or 'nessuna'})"
            )
        own = {n: own[n] for n in names}
    if not own:
        raise ValueError("nessuna strategia con kind nel file di configurazione")
    return own


def run_study(
    settings: Settings,
    *,
    names: Sequence[str] | None = None,
    progress: Callable[[str], Any] = print,
) -> Study:
    research = settings.research
    strategies = research_strategies(settings, names)
    market = HistoricalBars(CandleCache(Path(research.data_dir)), research.history_quote)
    symbols = sorted(
        {s for c in strategies.values() for s in (c.symbols or settings.symbols)},
        key=settings.symbols.index,
    )
    start = pd.Timestamp(research.start, tz="UTC")
    path = ExecutionPath.build(
        {s: market.bars(s, EXECUTION_TIMEFRAME) for s in symbols}, EXECUTION_TIMEFRAME, start=start
    )
    end = path.index[-1] + pd.Timedelta(seconds=EXECUTION_TIMEFRAME.seconds)
    windows = wf.make_windows(start, end, research.in_sample_months, research.out_of_sample_months)
    if not windows:
        raise ValueError("storico troppo corto per una finestra in-sample più una out-of-sample")
    rules, costs = Rules.from_settings(settings), Costs.from_settings(settings)
    initial = float(settings.paper.initial_balance)
    results = []
    for name, configured in strategies.items():
        kind, timeframe = configured.kind, configured.timeframe
        if kind is None or timeframe is None:  # excluded by research_strategies
            continue
        progress(f"{name}: {kind} {timeframe} ...")
        result = wf.walk_forward(
            name,
            KINDS[kind],
            timeframe=timeframe,
            basket=configured.symbols or settings.symbols,
            market=market,
            path=path,
            windows=windows,
            rules=rules,
            costs=costs,
            initial=initial,
            min_trades=research.min_trades,
            base_params=configured.params,
        )
        m = result.oos_metrics
        progress(
            f"{name}: out-of-sample CAGR {m.cagr:+.1%}, Sharpe {m.sharpe:.2f}, "
            f"max DD {m.max_drawdown:.1%}, {m.trades} trade -> {result.verdict.quality}"
        )
        results.append(result)
    ranked = wf.rank(results)
    correlation = wf.daily_returns(ranked).corr()
    members = wf.pick_portfolio(ranked, correlation, max_correlation=MAX_CORRELATION)
    kept = [r for r in ranked if r.verdict.kept][:MAX_COMBINED]
    progress(f"portafoglio: {2 ** len(kept) - 1} combinazioni con tutti i limiti del bot ...")
    combinations = {
        tuple(m.name for m in group): wf.portfolio(
            group, path, windows, rules=rules, costs=costs, initial=initial
        )
        for size in range(1, len(kept) + 1)
        for group in itertools.combinations(kept, size)
    }
    combined = combinations.get(tuple(m.name for m in members))
    if members and combined is None:  # a member beyond MAX_COMBINED
        combined = wf.portfolio(members, path, windows, rules=rules, costs=costs, initial=initial)
    first = windows[0].out_start
    return Study(
        settings=settings,
        quote=research.history_quote,
        symbols=symbols,
        windows=windows,
        start=first,
        end=end,
        costs=costs,
        initial=initial,
        ranked=ranked,
        correlation=correlation,
        members=members,
        portfolio=combined,
        portfolio_metrics=metrics.of_result(combined) if combined else None,
        combinations=combinations,
        benchmarks=benchmarks(market, symbols, first, end, costs=costs, initial=initial),
    )


# -------------------------------------------------------------------------- benchmarks


def _closes(
    market: HistoricalBars, symbol: str, start: pd.Timestamp, end: pd.Timestamp
) -> pd.Series:
    """Hourly closes indexed by close time, over (start, end]."""
    bars = market.bars(symbol, EXECUTION_TIMEFRAME)["close"]
    bars = bars.set_axis(bars.index + pd.Timedelta(seconds=EXECUTION_TIMEFRAME.seconds))
    return bars[(bars.index > start) & (bars.index <= end)]


def _benchmark(name: str, equity: pd.Series, exposure: pd.Series) -> Benchmark:
    empty = pd.DataFrame(columns=["entry_time", "exit_time", "pnl", "return", "r"])
    return Benchmark(name, equity, metrics.compute(equity, empty, exposure))


def benchmarks(
    market: HistoricalBars,
    symbols: Sequence[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    *,
    costs: Costs,
    initial: float,
) -> list[Benchmark]:
    """What the same months gave without the strategies, at the same costs per trade.

    - BTC bought at the start and held;
    - the basket's coins already listed at the start, equal parts, bought and held;
    - BTC held only while its daily close is above the 200-day average.
    """
    entry = (1 + costs.half_spread) * (1 + costs.slippage)
    exit_ = (1 - costs.half_spread) * (1 - costs.slippage) * (1 - costs.fee)
    found: list[Benchmark] = []
    btc = next((s for s in symbols if s.split("/")[0] == BTC), None)
    if btc is not None:
        closes = _closes(market, btc, start, end).ffill()
        held = initial * (1 - costs.fee) / entry * closes / closes.iloc[0] * exit_
        found.append(_benchmark("BTC comprato e tenuto", held, pd.Series(1.0, held.index)))

        daily = market.bars(btc, Timeframe.D1)["close"]
        above = (daily > daily.rolling(TREND_FILTER_DAYS).mean()).astype("float64")
        above = above.set_axis(above.index + pd.Timedelta(days=1))  # known at the daily close
        returns = closes.pct_change().fillna(0.0)
        # Each hour is held when the last daily close before its open was above the average.
        opens = closes.index - pd.Timedelta(seconds=EXECUTION_TIMEFRAME.seconds)
        position = above.reindex(opens, method="ffill").fillna(0.0).set_axis(closes.index)
        switches = position.diff().abs().fillna(position.iloc[0])
        cost = 1 - costs.fee - costs.half_spread - costs.slippage
        growth = (1 + position * returns) * np.where(switches > 0, cost, 1.0)
        timed = initial * growth.cumprod()
        found.append(
            _benchmark(f"BTC sopra la media a {TREND_FILTER_DAYS} giorni", timed, position)
        )

    listed = {}
    for symbol in symbols:
        closes = _closes(market, symbol, start, end)
        if not closes.empty and closes.index[0] <= start + pd.Timedelta(days=1):
            listed[symbol] = closes
    if listed:
        frame = pd.concat(listed, axis=1).ffill()
        share = initial * (1 - costs.fee) / entry / len(listed)
        basket = (frame / frame.iloc[0] * share).sum(axis=1) * exit_
        found.append(
            _benchmark(
                f"Paniere 1/{len(listed)} comprato e tenuto", basket, pd.Series(1.0, basket.index)
            )
        )
    return found
