"""Live signals of the bot's own strategies (docs/STRATEGIES.md).

At every close of a bar of a strategy's timeframe, ``DELAY`` later (the exchange
publishes the bar), the runner loads the closed bars the strategy reads,
computes its signals with the code of the backtests and acts on them for every
symbol of its basket, as the backtests do:

- an entry on the bar just closed, with no position of the strategy on the
  symbol and no signal of it still to be processed: a buy at market with the
  strategy's stop (and its take profit or trailing stop, when it has them);
- an exit on a bar closed since the entry of an open position: a close. The last
  ``CATCH_UP_BARS`` bars are read, so an exit on a bar missed while the engine
  was down, or a close that failed, is sent at the next bar instead of being lost;
- an open position held for ``max_bars`` bars or more: a close (time exit).

The signals have a deterministic id (strategy, symbol, timeframe, bar close,
action): computing the same bar again, after a restart for instance, cannot
send a signal twice, because the database refuses the copy. They are stored with
source ``internal`` and go through the Validator and the Risk Manager like every
other signal.

A strategy switched off (settings file or Telegram) opens nothing, but still
sends the exits of the positions it holds: switching it off stops new trades,
it does not take the exit rule away from the open ones.

A series without the bar just closed sends nothing: no signal is better than
one computed on incomplete data. The bar is tried again every ``RETRY``.
Entries are computed only while their signal can still reach the Validator in
time (``sources.internal.max_age_seconds``): a late entry is not the trade of the
backtests, so the entries of a late bar are dropped, with a message unless the
bar was already too old when the engine started. Exits are computed late too,
dated at the moment they are computed: a late exit is better than none.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pandas as pd
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.config.settings import Settings
from ksb.core.enums import Action, Mode, PositionStatus, Priority, SignalStatus, Timeframe
from ksb.core.signal import Signal, make_internal_signal_id
from ksb.core.timeutil import Clock
from ksb.db.models import Position, SignalRecord
from ksb.db.session import Database
from ksb.execution.adapters.base import MAX_CANDLES, BrokerAdapter, Candle, ExchangeError
from ksb.ingestion.store import store_signal
from ksb.observability import messages
from ksb.observability.audit import notify
from ksb.observability.logging import get_logger
from ksb.research.data import frame_of
from ksb.runtime.errors import StartupRefused
from ksb.strategies import configured_strategies
from ksb.strategies.base import Strategy
from ksb.validation.strategies import strategy_enabled

SOURCE = "internal"
DELAY = timedelta(seconds=15)  # after a close, before reading the bar
RETRY = timedelta(seconds=15)  # a bar without its data is tried again after this
SAFETY = timedelta(seconds=30)  # an entry reaches the Validator this much before its max age
MIN_MAX_AGE_SECONDS = 60  # sources.internal.max_age_seconds: room for DELAY, a retry, SAFETY
CATCH_UP_BARS = 10  # exits read on the last bars: far inside the warm-up, as in the backtests
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MONDAY = datetime(1970, 1, 5, tzinfo=UTC)  # weekly bars start on Mondays, as on Binance
SeriesKey = tuple[str, Timeframe]


def last_close(moment: datetime, timeframe: Timeframe) -> datetime:
    """The latest bar close at or before ``moment``: bars in UTC, weeks from Monday."""
    origin = MONDAY if timeframe is Timeframe.W1 else EPOCH
    elapsed = int((moment - origin).total_seconds())
    return origin + timedelta(seconds=elapsed - elapsed % timeframe.seconds)


def _step(timeframe: Timeframe) -> timedelta:
    return timedelta(seconds=timeframe.seconds)


def _decimal(value: Any) -> Decimal | None:
    """A float of the signal frame as a price: 12 significant digits; None for NaN."""
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return Decimal(format(number, ".12g"))


class LiveBars:
    """The bars loaded for one round, in the shape the strategies read (``Bars``)."""

    def __init__(self, frames: dict[SeriesKey, pd.DataFrame]) -> None:
        self.frames = frames

    def bars(self, symbol: str, timeframe: Timeframe) -> pd.DataFrame:
        return self.frames[(symbol, timeframe)]


@dataclass(frozen=True, slots=True)
class _Bar:
    """A bar to act on: ``entries`` when the strategy is on and the bar still fresh."""

    close: datetime
    entries: bool
    late: bool


class StrategyRunner:
    def __init__(
        self,
        *,
        db: Database,
        settings: Settings,
        adapter: BrokerAdapter,
        mode: Mode,
        venue: str,
        clock: Clock,
    ) -> None:
        self.db = db
        self.settings = settings
        self.adapter = adapter
        self.mode = mode
        self.venue = venue
        self.clock = clock
        self.strategies: dict[str, Strategy[Any]] = {}
        self.log = get_logger("strategies")
        self._started: datetime | None = None
        self._done: dict[str, datetime] = {}  # strategy -> close of the last bar handled
        self._dropped: dict[str, datetime] = {}  # strategy -> last bar whose entries dropped
        self._retry_at: datetime | None = None

    # ================================================================== startup

    def check(self) -> None:
        """Build the strategies of the settings file; a wrong one refuses the start."""
        try:
            built = configured_strategies(self.settings)
        except ValueError as exc:
            raise StartupRefused(f"strategie: {exc}") from None
        # Basket and timeframe are checked with the settings file; the source here.
        source = self.settings.sources.get(SOURCE)
        for name in built:
            if not self.settings.strategies[name].enabled:
                continue
            if source is None or not source.enabled:
                raise StartupRefused(
                    f"strategia {name}: la sorgente internal è spenta (sources.internal)"
                )
            if source.max_age_seconds < MIN_MAX_AGE_SECONDS:
                raise StartupRefused(
                    f"strategia {name}: sources.internal.max_age_seconds deve essere almeno "
                    f"{MIN_MAX_AGE_SECONDS}"
                )
        self.strategies = built
        self._started = self.clock.now()
        if built:
            self.log.info("strategies_ready", strategies=sorted(built))

    # ================================================================== the round

    def run(self) -> None:
        """Act on every strategy with a bar closed since its last round."""
        if self._started is None:
            raise RuntimeError("strategies used before check")
        now = self.clock.now()
        if self._retry_at is not None and now < self._retry_at:
            return
        self._retry_at = None
        due = {
            name: close
            for name, strategy in self.strategies.items()
            if self._done.get(name) != (close := last_close(now - DELAY, strategy.timeframe))
        }
        if not due:
            return
        source = self.settings.sources.get(SOURCE)
        max_age = timedelta(seconds=source.max_age_seconds if source else 0)
        with self.db.transaction() as s:
            enabled = {name: strategy_enabled(s, self.settings, name) for name in due}
            holding = self._holding(s)
        work: dict[str, _Bar] = {}
        for name, close in due.items():
            deadline = close + max_age - SAFETY
            late = now > deadline
            if late and enabled[name]:
                # Already too old at the start: due while the engine was down, which
                # the guardian reports; the previous engine may even have handled it.
                self._entries_dropped(name, close, quietly=deadline < self._started)
            if (enabled[name] and not late) or name in holding:
                work[name] = _Bar(close=close, entries=enabled[name] and not late, late=late)
            else:
                self._done[name] = close  # nothing to open, nothing to exit
        if not work:
            return
        try:
            frames, missing = self._load(work, now)
        except ExchangeError as exc:
            self.log.warning("strategy_data_failed", error=str(exc))
            self._retry_at = now + RETRY
            return
        market = LiveBars(frames)
        for name, bar in work.items():
            strategy = self.strategies[name]
            lacking = sorted(f"{s} {t.value}" for s, t in self._series(strategy) & missing)
            if lacking:
                self.log.info("strategy_bar_not_ready", strategy=name, series=lacking)
                self._retry_at = now + RETRY
                continue
            try:
                self._round(name, strategy, bar, market, now)
            except Exception:
                # One strategy's failure must not stop the others (their exits above all).
                self.log.exception("strategy_failed", strategy=name)
                self._failed(name)
                self._retry_at = now + RETRY
                continue
            self._done[name] = bar.close

    def _entries_dropped(self, name: str, close: datetime, *, quietly: bool) -> None:
        if self._dropped.get(name) == close:
            return
        self._dropped[name] = close
        self.log.warning("strategy_entries_dropped", strategy=name, close=close)
        if quietly:
            return
        with self.db.transaction() as s:
            notify(
                s,
                priority=Priority.WARNING,
                kind="strategy",
                body=messages.strategy_entries_dropped(
                    self.mode,
                    name,
                    self.strategies[name].timeframe.value,
                    messages.local_time(close),
                ),
                now=self.clock.now(),
                throttle_key=f"strategy_late:{name}"[:64],
            )

    def _failed(self, name: str) -> None:
        with self.db.transaction() as s:
            notify(
                s,
                priority=Priority.CRITICAL,
                kind="strategy",
                body=messages.strategy_failed(self.mode, name),
                now=self.clock.now(),
                throttle_key=f"strategy_failed:{name}"[:64],
            )

    def _holding(self, s: Session) -> set[str]:
        """Strategies with a position not yet closed: their exits are still due."""
        rows = s.scalars(
            select(Position.strategy)
            .where(Position.mode == self.mode, Position.venue == self.venue)
            .where(Position.status != PositionStatus.CLOSED)
            .distinct()
        )
        return set(rows)

    # ================================================================== data

    def _series(self, strategy: Strategy[Any]) -> set[SeriesKey]:
        return {(f.symbol, f.timeframe) for s in strategy.basket for f in strategy.feeds(s)}

    def _load(
        self, names: Iterable[str], now: datetime
    ) -> tuple[dict[SeriesKey, pd.DataFrame], set[SeriesKey]]:
        """The closed bars the strategies read, and the series without their latest bar."""
        counts: dict[SeriesKey, int] = {}
        for name in names:
            strategy = self.strategies[name]
            feeds = [f for s in strategy.basket for f in strategy.feeds(s)]
            warmup = max(f.warmup for f in feeds)  # as the live/backtest equivalence test
            for feed in feeds:
                key = (feed.symbol, feed.timeframe)
                counts[key] = max(counts.get(key, 0), warmup)
        frames: dict[SeriesKey, pd.DataFrame] = {}
        missing: set[SeriesKey] = set()
        for (symbol, timeframe), count in sorted(counts.items()):
            latest = last_close(now - DELAY, timeframe) - _step(timeframe)  # its opening
            start = latest - (count - 1) * _step(timeframe)
            candles = self._fetch(symbol, timeframe, start, latest)
            frame = frame_of([c for c in candles if c.open_time <= latest])
            frames[(symbol, timeframe)] = frame
            if frame.empty or frame.index[-1] != latest:
                missing.add((symbol, timeframe))
        return frames, missing

    def _fetch(
        self, symbol: str, timeframe: Timeframe, start: datetime, latest: datetime
    ) -> list[Candle]:
        candles: list[Candle] = []
        while True:
            batch = self.adapter.fetch_candles(symbol, timeframe, start=start, limit=MAX_CANDLES)
            candles.extend(batch)
            if len(batch) < MAX_CANDLES or batch[-1].open_time >= latest:
                return candles
            start = batch[-1].open_time + _step(timeframe)

    # ================================================================== signals

    def _round(
        self, name: str, strategy: Strategy[Any], bar: _Bar, market: LiveBars, now: datetime
    ) -> None:
        opening = bar.close - _step(strategy.timeframe)
        for symbol in strategy.basket:
            frame = strategy.signals(symbol, market)
            if frame.empty or frame.index[-1] != opening:
                self.log.warning("strategy_row_missing", strategy=name, symbol=symbol)
                continue
            signal = self._decide(name, strategy, symbol, bar, frame, now)
            if signal is None:
                continue
            stored = store_signal(self.db, signal, self.clock)
            self.log.info(
                "strategy_signal",
                strategy=name,
                symbol=symbol,
                action=signal.action,
                reason=signal.metadata.get("reason"),
                signal=stored.record_id,
                duplicate=stored.duplicate,
            )

    def _decide(
        self,
        name: str,
        strategy: Strategy[Any],
        symbol: str,
        bar: _Bar,
        frame: pd.DataFrame,
        now: datetime,
    ) -> Signal | None:
        with self.db.transaction() as s:
            waiting = s.scalars(
                select(SignalRecord.id)
                .where(SignalRecord.mode == self.mode)
                .where(SignalRecord.strategy == name, SignalRecord.symbol == symbol)
                .where(SignalRecord.status == SignalStatus.RECEIVED)
                .limit(1)
            ).first()
            position = s.scalars(
                select(Position)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.strategy == name, Position.symbol == symbol)
                .where(Position.status != PositionStatus.CLOSED)
                .limit(1)
            ).first()
            status = None if position is None else position.status
            held_since = None if position is None else self._held_since(s, position)
        if waiting is not None:
            return None  # one signal at a time per strategy and symbol
        if status is None:
            row = frame.iloc[-1]
            if bar.entries and bool(row["entry"]):
                return self._entry(name, strategy, symbol, bar.close, row)
            return None
        if status is not PositionStatus.OPEN:
            return None  # entering, closing or to be checked by hand: not ours to touch
        step = _step(strategy.timeframe)
        stamp = now if bar.late else bar.close
        recent = frame.iloc[-CATCH_UP_BARS:]
        if held_since is not None:
            recent = recent[recent.index + step > held_since]  # bars closed after the entry
        if bool(recent["exit"].any()):
            return self._close(name, strategy, symbol, bar.close, stamp, "signal")
        limit = strategy.max_bars
        if limit is not None and held_since is not None and bar.close - held_since >= limit * step:
            return self._close(name, strategy, symbol, bar.close, stamp, "max_bars")
        return None

    def _held_since(self, s: Session, position: Position) -> datetime | None:
        """Close of the bar of the entry signal: the backtests count the bars from there."""
        if position.open_signal_id is not None:
            record = s.get(SignalRecord, position.open_signal_id)
            if record is not None:
                return record.signal_ts
        return position.opened_at

    def _entry(
        self, name: str, strategy: Strategy[Any], symbol: str, close: datetime, row: pd.Series
    ) -> Signal | None:
        trailing = _decimal(row["trailing_pct"])
        return self._signal(
            name,
            strategy,
            symbol,
            close,
            Action.BUY,
            stamp=close,
            metadata={"kind": strategy.kind},
            price=_decimal(row["price"]),
            stop_loss=_decimal(row["stop"]),
            take_profit=_decimal(row["take_profit"]),
            trailing_stop_pct=None if trailing is None else round(trailing, 6),
        )

    def _close(
        self,
        name: str,
        strategy: Strategy[Any],
        symbol: str,
        close: datetime,
        stamp: datetime,
        reason: str,
    ) -> Signal | None:
        return self._signal(
            name,
            strategy,
            symbol,
            close,
            Action.CLOSE,
            stamp=stamp,
            metadata={"kind": strategy.kind, "reason": reason},
        )

    def _signal(
        self,
        name: str,
        strategy: Strategy[Any],
        symbol: str,
        close: datetime,
        action: Action,
        *,
        stamp: datetime,
        metadata: dict[str, str],
        **prices: Decimal | None,
    ) -> Signal | None:
        try:
            return Signal(
                signal_id=make_internal_signal_id(name, symbol, strategy.timeframe, close, action),
                source=SOURCE,
                strategy=name,
                symbol=symbol,
                action=action,
                timeframe=strategy.timeframe,
                timestamp=stamp,
                metadata=metadata,
                **prices,
            )
        except ValidationError as exc:
            # The strategy produced values a signal cannot carry: its parameters are wrong.
            self.log.error("strategy_signal_invalid", strategy=name, symbol=symbol, error=str(exc))
            with self.db.transaction() as s:
                notify(
                    s,
                    priority=Priority.WARNING,
                    kind="strategy",
                    body=messages.strategy_signal_invalid(self.mode, name, symbol),
                    now=self.clock.now(),
                    throttle_key=f"strategy_invalid:{name}"[:64],
                )
            return None
