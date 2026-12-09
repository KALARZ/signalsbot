"""Walk-forward analysis: parameters chosen on the past, judged on the months after.

For each strategy:

1. every point of its small research grid (``Strategy.GRID``) is simulated over
   the whole history, alone, with the bot's sizing and costs but without the
   account's loss limits (``run_backtest(brakes=False)``);
2. rolling windows: ``in_sample_months`` to choose, the following
   ``out_of_sample_months`` to judge, moving forward by the out-of-sample length.
   In each in-sample window every grid point gets the Sharpe ratio of its daily
   returns (``POOR_SCORE`` with fewer than ``MIN_IN_SAMPLE_TRADES`` trades), and
   its *robust score* is the lower of that Sharpe and the mean Sharpe of its
   neighbours in the grid: the choice falls on a good point among good points,
   never on a lone peak, which is usually noise;
3. the signals of each out-of-sample window come from the parameters chosen just
   before it. Stitched together they are simulated once, as the bot would have
   traded them with its configuration renewed at every window.

Out-of-sample figures come only from that last simulation. In-sample figures are
those of the chosen parameters on their own in-sample windows: optimistic by
construction, and the comparison of the two measures the decay.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise, product
from typing import Any

import numpy as np
import pandas as pd

from ksb.core.enums import Timeframe
from ksb.research import metrics
from ksb.research.backtest import BacktestResult, Costs, ExecutionPath, Rules, Stream, run_backtest
from ksb.research.metrics import Metrics
from ksb.strategies.base import Bars, Strategy

MIN_IN_SAMPLE_TRADES = 15
#: Score of a grid point that cannot be judged (too few trades, no movement).
POOR_SCORE = -1.0
#: Out-of-sample Sharpe below this share of the in-sample one: the strategy collapses.
MIN_SHARPE_RETENTION = 0.3
#: A tail shorter than this is not worth an out-of-sample window.
MIN_WINDOW = pd.Timedelta(days=28)
IN_SAMPLE_KEYS = (
    "roi",
    "cagr",
    "sharpe",
    "sortino",
    "max_drawdown",
    "calmar",
    "profit_factor",
    "win_rate",
    "exposure",
    "avg_trade",
    "avg_r",
    "avg_days_held",
)


@dataclass(frozen=True, slots=True)
class Window:
    number: int
    in_start: pd.Timestamp
    out_start: pd.Timestamp
    out_end: pd.Timestamp


def make_windows(
    start: pd.Timestamp, end: pd.Timestamp, in_months: int, out_months: int
) -> list[Window]:
    """Rolling windows; the last out-of-sample one may be shorter than the others."""
    windows: list[Window] = []
    in_start = start
    while True:
        out_start = in_start + pd.DateOffset(months=in_months)
        out_end = min(out_start + pd.DateOffset(months=out_months), end)
        if out_end - out_start < MIN_WINDOW:
            break
        windows.append(Window(len(windows) + 1, in_start, out_start, out_end))
        if out_end >= end:
            break
        in_start = in_start + pd.DateOffset(months=out_months)
    return windows


def months_between(start: pd.Timestamp, end: pd.Timestamp) -> int:
    return int((end.year - start.year) * 12 + end.month - start.month)


@dataclass(frozen=True, slots=True)
class Candidate:
    """A point of the grid: its parameters and its position along each dimension."""

    params: dict[str, Any]
    coords: tuple[int, ...]

    @property
    def label(self) -> str:
        return ", ".join(f"{k}={v}" for k, v in self.params.items())


def grid_candidates(grid: Mapping[str | tuple[str, ...], Sequence[Any]]) -> list[Candidate]:
    """Every point of the grid; names in a tuple take their values together."""
    dimensions = list(grid.items())
    found = []
    for coords in product(*(range(len(values)) for _, values in dimensions)):
        params: dict[str, Any] = {}
        for (names, values), position in zip(dimensions, coords, strict=True):
            value = values[position]
            if isinstance(names, tuple):
                params.update(zip(names, value, strict=True))
            else:
                params[names] = value
        found.append(Candidate(params, coords))
    return found


def robust_scores(
    scores: Sequence[float] | np.ndarray, candidates: Sequence[Candidate]
) -> np.ndarray:
    """min(own score, mean score of the neighbours one step away along each dimension).

    At the edge of the grid (or next to an invalid combination) the mean is over the
    neighbours there are; a grid of one point keeps its own score.
    """
    by_coords = {c.coords: n for n, c in enumerate(candidates)}
    values = np.asarray(scores, dtype="float64")
    robust = values.copy()
    for n, candidate in enumerate(candidates):
        around = []
        for axis in range(len(candidate.coords)):
            for move in (-1, 1):
                coords = list(candidate.coords)
                coords[axis] += move
                other = by_coords.get(tuple(coords))
                if other is not None:
                    around.append(values[other])
        if around:
            robust[n] = min(values[n], float(np.mean(around)))
    return robust


def central(candidates: Sequence[Candidate]) -> int:
    """The point nearest the middle of the grid: the choice when nothing can be judged."""
    sizes = [max(c.coords[axis] for c in candidates) for axis in range(len(candidates[0].coords))]
    distance = [
        sum(abs(c - size / 2) for c, size in zip(candidate.coords, sizes, strict=True))
        for candidate in candidates
    ]
    return int(np.argmin(distance))


def choose(
    scores: Sequence[float], candidates: Sequence[Candidate], previous: int | None
) -> tuple[int, float]:
    """The best robust score (ties: the best own score). Nothing judged: keep the last choice."""
    values = np.asarray(scores, dtype="float64")
    if values.max() <= POOR_SCORE:
        return (previous if previous is not None else central(candidates)), POOR_SCORE
    robust = robust_scores(values, candidates)
    best = int(np.lexsort((values, robust))[-1])
    return best, float(robust[best])


@dataclass(slots=True)
class CandidateRun:
    candidate: Candidate
    strategy: Strategy[Any]
    signals: dict[str, pd.DataFrame]
    result: BacktestResult
    trades: pd.DataFrame


@dataclass(slots=True)
class WindowChoice:
    window: Window
    chosen: Candidate
    score: float  # robust in-sample score of the choice
    in_sample: Metrics
    out_sample: Metrics | None = None


@dataclass(slots=True)
class Verdict:
    kept: bool
    quality: str  # buona | discreta | mediocre | scartata
    reasons: list[str] = field(default_factory=list)


@dataclass(slots=True)
class WalkForward:
    name: str
    strategy: Strategy[Any]  # with the parameters chosen on the latest data: the ones to use
    current: Candidate
    current_in_sample: Metrics
    candidates: int
    windows: list[WindowChoice]
    oos: BacktestResult
    oos_metrics: Metrics
    in_sample_mean: dict[str, float]
    streams: list[Stream]
    verdict: Verdict
    stability: float  # share of out-of-sample windows without a loss (no trades counts)
    window_sharpe_std: float
    param_changes: int
    #: The configured parameters (or the defaults), never changed, over the same months.
    fixed_metrics: Metrics

    @property
    def sharpe_retention(self) -> float:
        """Out-of-sample Sharpe over the mean in-sample Sharpe."""
        reference = self.in_sample_mean["sharpe"]
        return self.oos_metrics.sharpe / reference if reference > 0 else math.nan

    @property
    def efficiency(self) -> float:
        """Walk-forward efficiency: out-of-sample CAGR over the mean in-sample CAGR."""
        reference = self.in_sample_mean["cagr"]
        return self.oos_metrics.cagr / reference if reference > 0 else math.nan


def streams_of(
    name: str, strategy: Strategy[Any], signals: Mapping[str, pd.DataFrame]
) -> list[Stream]:
    return [
        Stream(name, symbol, strategy.timeframe, frame, strategy.max_bars)
        for symbol, frame in signals.items()
    ]


def score(run: CandidateRun, start: pd.Timestamp, end: pd.Timestamp) -> float:
    """Sharpe of the daily returns over [start, end); only data before ``end`` are read."""
    equity = run.result.equity
    part = equity[(equity.index >= start) & (equity.index < end)]
    count = 0
    if not run.trades.empty:
        opened = run.trades["entry_time"]
        count = int(((opened >= start) & (opened < end)).sum())
    if count < MIN_IN_SAMPLE_TRADES or len(part) < 2:
        return POOR_SCORE
    returns = metrics.daily_returns(part)
    std = float(returns.std(ddof=1))
    if not std > 0:
        return POOR_SCORE
    return float(returns.mean()) / std * math.sqrt(metrics.DAYS_PER_YEAR)


def stitch(
    signals: Sequence[Mapping[str, pd.DataFrame]],
    periods: Sequence[tuple[pd.Timestamp, pd.Timestamp]],
    timeframe: Timeframe,
) -> dict[str, pd.DataFrame]:
    """Per symbol, the rows of ``signals[k]`` whose bar closes within ``periods[k]``."""
    step = pd.Timedelta(seconds=timeframe.seconds)
    stitched: dict[str, pd.DataFrame] = {}
    for symbol in signals[0]:
        parts = []
        for frames, (start, end) in zip(signals, periods, strict=True):
            frame = frames[symbol]
            closes = frame.index + step
            parts.append(frame[(closes >= start) & (closes < end)])
        stitched[symbol] = pd.concat(parts)
    return stitched


def cut(path: ExecutionPath, start: pd.Timestamp, end: pd.Timestamp) -> ExecutionPath:
    """The bars of ``path`` opening in [start, end)."""
    keep = np.flatnonzero((path.index >= start) & (path.index < end))
    first, last = int(keep[0]), int(keep[-1]) + 1

    def part(series: dict[str, list[float]]) -> dict[str, list[float]]:
        return {symbol: values[first:last] for symbol, values in series.items()}

    return ExecutionPath(
        path.index[first:last],
        path.timeframe,
        part(path.open),
        part(path.high),
        part(path.low),
        part(path.close),
    )


def out_of_sample_path(path: ExecutionPath, windows: Sequence[Window]) -> ExecutionPath:
    """From the bar closing at the first out-of-sample start: its signals execute at once."""
    step = pd.Timedelta(seconds=path.timeframe.seconds)
    return cut(path, windows[0].out_start - step, windows[-1].out_end)


def judge(oos: Metrics, in_sample_mean: Mapping[str, float], *, min_trades: int) -> Verdict:
    reasons = []
    if oos.trades < min_trades:
        reasons.append(f"troppo pochi trade out-of-sample ({oos.trades}, minimo {min_trades})")
    if oos.roi <= 0 or oos.sharpe <= 0:
        reasons.append("in perdita out-of-sample")
    reference = in_sample_mean["sharpe"]
    if 0 < oos.sharpe < MIN_SHARPE_RETENTION * reference:
        reasons.append(
            f"crolla out-of-sample: Sharpe da {reference:.2f} in-sample a {oos.sharpe:.2f}"
        )
    if reasons:
        return Verdict(kept=False, quality="scartata", reasons=reasons)
    if oos.sharpe >= 1.0 and oos.calmar >= 0.5:
        return Verdict(kept=True, quality="buona")
    if oos.sharpe >= 0.5:
        return Verdict(kept=True, quality="discreta")
    return Verdict(kept=True, quality="mediocre")


def _finite_mean(values: Sequence[float]) -> float:
    finite = [v for v in values if math.isfinite(v)]
    return float(np.mean(finite)) if finite else math.nan


def walk_forward(
    name: str,
    cls: type[Strategy[Any]],
    *,
    timeframe: Timeframe,
    basket: Sequence[str],
    market: Bars,
    path: ExecutionPath,
    windows: Sequence[Window],
    rules: Rules,
    costs: Costs,
    initial: float,
    min_trades: int,
    base_params: Mapping[str, Any] | None = None,
    grid: Mapping[str | tuple[str, ...], Sequence[Any]] | None = None,
) -> WalkForward:
    """Walk-forward analysis of one strategy over ``windows`` (see the module's docstring)."""
    runs: list[CandidateRun] = []
    for candidate in grid_candidates(cls.GRID if grid is None else grid):
        try:
            strategy = cls.build(
                {**(base_params or {}), **candidate.params}, timeframe=timeframe, basket=basket
            )
        except ValueError:  # a combination the strategy refuses (pydantic's errors included)
            continue
        signals = {symbol: strategy.signals(symbol, market) for symbol in basket}
        result = run_backtest(
            streams_of(name, strategy, signals),
            path,
            rules=rules,
            costs=costs,
            initial=initial,
            brakes=False,
        )
        runs.append(CandidateRun(candidate, strategy, signals, result, result.trades_frame()))
    if not runs:
        raise ValueError(f"{name}: no valid combination of parameters in the grid")
    candidates = [run.candidate for run in runs]

    def pick(start: pd.Timestamp, end: pd.Timestamp, previous: int | None) -> tuple[int, float]:
        return choose([score(run, start, end) for run in runs], candidates, previous)

    def in_sample(index: int, start: pd.Timestamp, end: pd.Timestamp) -> Metrics:
        run = runs[index]
        return metrics.compute(
            run.result.equity, run.trades, run.result.exposure, start=start, end=end
        )

    choices: list[WindowChoice] = []
    chosen: list[int] = []
    for window in windows:
        index, robust = pick(window.in_start, window.out_start, chosen[-1] if chosen else None)
        chosen.append(index)
        choices.append(
            WindowChoice(
                window,
                candidates[index],
                robust,
                in_sample(index, window.in_start, window.out_start),
            )
        )

    stitched = stitch(
        [runs[index].signals for index in chosen],
        [(w.out_start, w.out_end) for w in windows],
        timeframe,
    )
    last = runs[chosen[-1]].strategy
    streams = streams_of(name, last, stitched)
    oos = run_backtest(
        streams,
        out_of_sample_path(path, windows),
        rules=rules,
        costs=costs,
        initial=initial,
        brakes=False,
    )
    oos_trades = oos.trades_frame()
    for choice in choices:
        choice.out_sample = metrics.compute(
            oos.equity,
            oos_trades,
            oos.exposure,
            start=choice.window.out_start,
            end=choice.window.out_end,
        )
    oos_metrics = metrics.compute(oos.equity, oos_trades, oos.exposure)

    # The comparison: the configured parameters, never renewed, over the same months.
    fixed = cls.build(base_params or {}, timeframe=timeframe, basket=basket)
    same = next((r for r in runs if r.strategy.params == fixed.params), None)
    fixed_signals = (
        same.signals if same else {symbol: fixed.signals(symbol, market) for symbol in basket}
    )
    fixed_run = run_backtest(
        streams_of(
            name,
            fixed,
            stitch([fixed_signals], [(windows[0].out_start, windows[-1].out_end)], timeframe),
        ),
        out_of_sample_path(path, windows),
        rules=rules,
        costs=costs,
        initial=initial,
        brakes=False,
    )

    # The parameters for now: chosen, as at every window, on the latest in-sample months.
    end = windows[-1].out_end
    now_start = end - pd.DateOffset(
        months=months_between(windows[-1].in_start, windows[-1].out_start)
    )
    now, _ = pick(now_start, end, chosen[-1])

    in_sample_mean = {
        key: _finite_mean([getattr(c.in_sample, key) for c in choices]) for key in IN_SAMPLE_KEYS
    }
    in_sample_mean["trades"] = float(np.mean([c.in_sample.trades for c in choices]))
    out_windows = [c.out_sample for c in choices if c.out_sample is not None]
    return WalkForward(
        name=name,
        strategy=runs[now].strategy,
        current=candidates[now],
        current_in_sample=in_sample(now, now_start, end),
        candidates=len(runs),
        windows=choices,
        oos=oos,
        oos_metrics=oos_metrics,
        in_sample_mean=in_sample_mean,
        streams=streams,
        verdict=judge(oos_metrics, in_sample_mean, min_trades=min_trades),
        stability=float(np.mean([w.roi >= 0 for w in out_windows])),
        window_sharpe_std=float(np.std([w.sharpe for w in out_windows])),
        param_changes=sum(1 for a, b in pairwise(chosen) if a != b),
        fixed_metrics=metrics.of_result(fixed_run),
    )


def rank(results: Sequence[WalkForward]) -> list[WalkForward]:
    """Kept strategies first, each group by its mean rank in OOS Sharpe, Calmar and stability."""
    if not results:
        return []

    def ranks(values: Sequence[float]) -> list[float]:
        return list(pd.Series(values, dtype="float64").rank(ascending=False, method="average"))

    sharpe = ranks([r.oos_metrics.sharpe for r in results])
    calmar = ranks([r.oos_metrics.calmar for r in results])
    stable = ranks([r.stability for r in results])
    place = {
        r.name: (a + b + c) / 3 for r, a, b, c in zip(results, sharpe, calmar, stable, strict=True)
    }
    return sorted(results, key=lambda r: (not r.verdict.kept, place[r.name]))


def daily_returns(results: Sequence[WalkForward]) -> pd.DataFrame:
    return pd.concat(
        {r.name: metrics.daily_returns(r.oos.equity) for r in results}, axis=1
    ).dropna()


def pick_portfolio(
    ranked: Sequence[WalkForward], correlation: pd.DataFrame, *, max_correlation: float
) -> list[WalkForward]:
    """Kept strategies in rank order, leaving out any too correlated with one already in."""
    chosen: list[WalkForward] = []
    for result in ranked:
        if not result.verdict.kept:
            continue
        if all(correlation.loc[result.name, o.name] <= max_correlation for o in chosen):
            chosen.append(result)
    return chosen


def portfolio(
    members: Sequence[WalkForward],
    path: ExecutionPath,
    windows: Sequence[Window],
    *,
    rules: Rules,
    costs: Costs,
    initial: float,
) -> BacktestResult:
    """The members' out-of-sample signals on one account, with every loss limit of the bot.

    Streams of better-ranked strategies come first: on the same bar they are served first.
    """
    streams = [stream for member in members for stream in member.streams]
    return run_backtest(
        streams,
        out_of_sample_path(path, windows),
        rules=rules,
        costs=costs,
        initial=initial,
        brakes=True,
    )
