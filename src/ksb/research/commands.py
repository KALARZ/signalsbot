"""Research commands of the command line: no database and no keys involved.

ksb data download [--symbol S ...] [--timeframe T ...] [--traded]
ksb walkforward [--strategy NAME ...] [--out DIR]
ksb backtest STRATEGY SYMBOL TIMEFRAME PERIOD [--update] [--chart FILE]

Bad input raises ``ValueError`` with an Italian message; the CLI turns it into a
refusal (exit code 2) that the Telegram bot relays as it is.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from ksb.config.settings import Settings
from ksb.core.enums import Timeframe
from ksb.core.timeutil import SystemClock
from ksb.execution.adapters.binance import BinanceAdapter
from ksb.research.backtest import BacktestResult, Costs, ExecutionPath, Rules, run_backtest
from ksb.research.data import CandleCache, CandleSource, HistoricalBars, gaps, history_symbol
from ksb.research.walkforward import cut, stitch, streams_of
from ksb.strategies import build_strategy

#: The bars on which every backtest executes, whatever the strategies' timeframes.
EXECUTION_TIMEFRAME = Timeframe.H1
ALL_SYMBOLS = ("tutti", "all")
#: 30d, 12w, 6m, 2y; also with the Italian letters g (giorni), s (settimane), a (anni).
PERIOD = re.compile(r"^(\d{1,3})([dgwsmya])$")
UNIT_DAYS = {"d": 1.0, "g": 1.0, "w": 7.0, "s": 7.0, "m": 30.44, "y": 365.25, "a": 365.25}
MIN_PERIOD_DAYS = 7
MAX_PERIOD_YEARS = 10


def _source(settings: Settings, quote: str | None) -> CandleSource:
    return BinanceAdapter.market_data(
        quote_asset=quote or settings.quote_asset, clock=SystemClock()
    )


def _since(settings: Settings) -> datetime:
    return datetime.combine(settings.research.download_from, datetime.min.time(), tzinfo=UTC)


def download(settings: Settings, args: argparse.Namespace) -> int:
    research = settings.research
    quote = None if args.traded else research.history_quote
    symbols = [history_symbol(s, quote) for s in (args.symbol or settings.symbols)]
    timeframes = sorted(
        {Timeframe(t) for t in args.timeframe}
        if args.timeframe
        else {*settings.timeframes, EXECUTION_TIMEFRAME},
        key=lambda t: t.seconds,
    )
    source = _source(settings, quote)
    cache = CandleCache(Path(research.data_dir))
    for symbol in symbols:
        for timeframe in timeframes:
            frame = cache.update(source, symbol, timeframe, since=_since(settings))
            if frame.empty:
                print(f"{symbol} {timeframe}: nessuna barra")
                continue
            holes = gaps(frame, timeframe)
            missing = sum(g.bars for g in holes)
            print(
                f"{symbol} {timeframe}: {len(frame)} barre dal {frame.index[0]:%Y-%m-%d} "
                f"al {frame.index[-1]:%Y-%m-%d %H:%M} UTC; mancanti {missing} in {len(holes)} buchi"
            )
    return 0


def walkforward(settings: Settings, args: argparse.Namespace) -> int:
    from ksb.research.report import write_study  # matplotlib: only when a report is written
    from ksb.research.study import run_study

    try:
        study = run_study(settings, names=args.strategy, progress=print)
    except LookupError as exc:  # no candles in the cache
        raise ValueError(str(exc)) from None
    out = (
        Path(args.out)
        if args.out
        else (Path(settings.research.reports_dir) / f"walkforward-{datetime.now(UTC):%Y%m%d-%H%M}")
    )
    report = write_study(study, out)
    print()
    for number, result in enumerate(study.ranked, start=1):
        m = result.oos_metrics
        print(
            f"{number}. {result.name} [{result.strategy.timeframe}] {result.verdict.quality}: "
            f"CAGR OOS {m.cagr:+.1%}, Sharpe {m.sharpe:.2f}, max DD {m.max_drawdown:.1%}, "
            f"{m.trades} trade; parametri attuali {result.current.label}"
        )
    print(f"\nReport: {report}")
    return 0


# -------------------------------------------------------------------------- one backtest


def parse_period(text: str) -> pd.DateOffset:
    match = PERIOD.match(text.strip().lower())
    if match is None:
        raise ValueError(f"periodo non valido '{text}': usa per esempio 30d, 12w, 6m o 2y")
    count, unit = int(match.group(1)), match.group(2)
    days = count * UNIT_DAYS[unit]
    if days < MIN_PERIOD_DAYS:
        raise ValueError(f"periodo troppo corto: almeno {MIN_PERIOD_DAYS} giorni")
    if days > MAX_PERIOD_YEARS * UNIT_DAYS["y"]:
        raise ValueError(f"periodo troppo lungo: al massimo {MAX_PERIOD_YEARS} anni")
    if unit in "dg":
        return pd.DateOffset(days=count)
    if unit in "ws":
        return pd.DateOffset(weeks=count)
    if unit == "m":
        return pd.DateOffset(months=count)
    return pd.DateOffset(years=count)


@dataclass(slots=True)
class SingleBacktest:
    title: str
    symbols: list[str]
    start: pd.Timestamp
    end: pd.Timestamp
    result: BacktestResult
    costs: Costs
    history: str


def single_backtest(
    settings: Settings,
    name: str,
    symbol_text: str,
    timeframe_text: str,
    period_text: str,
    *,
    source: CandleSource | None = None,
) -> SingleBacktest:
    """The configured strategy ``name``, with its current parameters, over the last period.

    With ``source`` the cache is brought up to date first (only the series needed).
    """
    configured = settings.strategies.get(name)
    if configured is None or configured.kind is None:
        own = sorted(n for n, s in settings.strategies.items() if s.kind is not None)
        raise ValueError(
            f"strategia sconosciuta '{name}' (disponibili: {', '.join(own) or 'nessuna'})"
        )
    usable = [t for t in Timeframe if t.seconds >= EXECUTION_TIMEFRAME.seconds]
    try:
        timeframe: Timeframe | None = Timeframe(timeframe_text.strip().lower())
    except ValueError:
        timeframe = None
    if timeframe is None or timeframe not in usable:
        raise ValueError(
            f"timeframe non valido '{timeframe_text}' (usa {', '.join(t.value for t in usable)})"
        )
    offset = parse_period(period_text)
    basket = configured.symbols or settings.symbols
    wanted = symbol_text.strip().upper()
    if wanted.lower() in ALL_SYMBOLS:
        symbols = list(basket)
    else:
        symbol = wanted if "/" in wanted else f"{wanted}/{settings.quote_asset}"
        if symbol not in basket:
            raise ValueError(f"{symbol} non è tra i simboli della strategia {name}")
        symbols = [symbol]
    try:
        strategy = build_strategy(
            configured.kind, configured.params, timeframe=timeframe, basket=basket
        )
    except ValueError as exc:
        raise ValueError(f"strategia {name} sul {timeframe}: {exc}") from None

    research = settings.research
    cache = CandleCache(Path(research.data_dir))
    series = {(s, EXECUTION_TIMEFRAME) for s in symbols}
    series |= {(f.symbol, f.timeframe) for s in symbols for f in strategy.feeds(s)}
    if source is not None:
        for symbol, frame_timeframe in sorted(series, key=lambda f: (f[0], f[1].seconds)):
            cache.update(
                source,
                history_symbol(symbol, research.history_quote),
                frame_timeframe,
                since=_since(settings),
            )
    market = HistoricalBars(cache, research.history_quote)
    try:
        hourly = {s: market.bars(s, EXECUTION_TIMEFRAME) for s in symbols}
        signals = {s: strategy.signals(s, market) for s in symbols}
    except LookupError as exc:
        raise ValueError(str(exc)) from None
    step = pd.Timedelta(seconds=EXECUTION_TIMEFRAME.seconds)
    end = max(frame.index[-1] for frame in hourly.values()) + step
    start = end - offset
    if min(frame.index[0] for frame in hourly.values()) > start:
        raise ValueError(
            f"storico insufficiente: le candele iniziano il "
            f"{min(f.index[0] for f in hourly.values()):%d/%m/%Y}"
        )
    path = cut(ExecutionPath.build(hourly, EXECUTION_TIMEFRAME), start - step, end)
    streams = streams_of(name, strategy, stitch([signals], [(start, end)], timeframe))
    result = run_backtest(
        streams,
        path,
        rules=Rules.from_settings(settings),
        costs=Costs.from_settings(settings),
        initial=float(settings.paper.initial_balance),
        brakes=True,
    )
    return SingleBacktest(
        title=f"{name} [{timeframe}]",
        symbols=symbols,
        start=start,
        end=end,
        result=result,
        costs=Costs.from_settings(settings),
        history=research.history_quote or settings.quote_asset,
    )


def backtest(settings: Settings, args: argparse.Namespace) -> int:
    from ksb.research.report import backtest_text, equity_chart

    source = _source(settings, settings.research.history_quote) if args.update else None
    run = single_backtest(
        settings, args.strategy, args.symbol, args.timeframe, args.period, source=source
    )
    print(
        backtest_text(
            title=run.title,
            symbols=run.symbols,
            start=run.start,
            end=run.end,
            result=run.result,
            costs=run.costs,
            quote=settings.quote_asset,
            history=run.history,
        )
    )
    chart = (
        Path(args.chart)
        if args.chart
        else Path(settings.research.reports_dir)
        / f"backtest-{args.strategy}-{datetime.now(UTC):%Y%m%d-%H%M%S}.png"
    )
    chart.parent.mkdir(parents=True, exist_ok=True)
    equity_chart(
        run.result.equity,
        chart,
        title=f"Backtest {run.title} · {', '.join(s.split('/')[0] for s in run.symbols)}",
    )
    if not args.chart:
        print(f"\nGrafico: {chart}")
    return 0
