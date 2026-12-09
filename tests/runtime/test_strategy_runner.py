"""The engine's strategy step: the bot's own strategies, live, on the simulated exchange."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select, update
from sqlalchemy.engine import Engine

from ksb.config.settings import SourceSettings, StrategySettings
from ksb.core.enums import Action, PositionStatus, Priority, SignalStatus, Timeframe
from ksb.db.models import Position, SignalRecord
from ksb.execution.adapters.base import Candle, ExchangeUnavailable
from ksb.execution.reconcile import Reconciler
from ksb.observability import messages
from ksb.research.data import frame_of
from ksb.runtime.engine import EngineService
from ksb.runtime.errors import StartupRefused
from ksb.runtime.strategies import LiveBars, StrategyRunner, last_close
from ksb.strategies import KINDS, build_strategy
from ksb.strategies.base import Bars, Strategy, StrategyParams, frame
from ksb.validation.strategies import set_strategy_enabled
from tests.support.factories import BTC, ETH
from tests.support.world import MODE, World

D = Decimal
H4 = Timeframe.H4
DAY = datetime(2026, 12, 3, tzinfo=UTC)  # the fake clock starts at 08:00:05 of this day
ENTRY, EXIT, BOOM = 7.0, 8.0, 9.0  # bar volumes that script the test strategy


class ScriptedParams(StrategyParams):
    stop_pct: float = 2.0
    max_bars: int = 0


class Scripted(Strategy[ScriptedParams]):
    """Enters and exits where the volume of the bars says: the runner's rules alone."""

    kind = "scripted"
    title = "Di prova"
    Params = ScriptedParams

    def lookback(self) -> int:
        return 5

    def signals(self, symbol: str, market: Bars) -> pd.DataFrame:
        bars = market.bars(symbol, self.timeframe)
        volume, close = bars["volume"], bars["close"]
        if (volume == BOOM).any():
            raise RuntimeError("a bug in the strategy")
        return frame(
            bars.index,
            price=close,
            entry=volume == ENTRY,
            exit=volume == EXIT,
            stop=close * (1 - self.params.stop_pct / 100),
        )


@pytest.fixture(autouse=True)
def _scripted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(KINDS, Scripted.kind, Scripted)


class FakeLock:
    def __init__(self) -> None:
        self.is_held = False

    def acquire(self) -> bool:
        self.is_held = True
        return True

    def held(self) -> bool:
        return self.is_held

    def release(self) -> None:
        self.is_held = False


# ---------------------------------------------------------------------- helpers


def at(hour: int) -> datetime:
    """Opening of the 4h bar at ``hour`` of the test day (it closes 4 hours later)."""
    return DAY + timedelta(hours=hour)


def _world(engine: Engine, *, enabled: bool = True, **overrides: Any) -> World:
    params = overrides.pop("params", {})
    strategies = overrides.pop(
        "strategies",
        {
            "scripted": StrategySettings(
                enabled=enabled, kind="scripted", timeframes=[H4], params=params
            )
        },
    )
    return World.build(engine, strategies=strategies, **overrides)


def _series(
    world: World,
    symbol: str,
    marks: dict[datetime, float] | None = None,
    *,
    price: str = "90000",
    until: datetime | None = None,
) -> None:
    """Flat 4h bars at ``price`` (the quote of the simulated exchange), up to ``until``."""
    marks = marks or {}
    end = until or DAY + timedelta(days=3)
    level = D(price)
    candles = []
    moment = DAY - timedelta(days=40)
    while moment < end:
        volume = D(str(marks.get(moment, 1.0)))
        candles.append(Candle(moment, level, level * D("1.001"), level * D("0.999"), level, volume))
        moment += timedelta(hours=4)
    world.exchange.set_candles(symbol, H4, candles)


def _runner(world: World) -> StrategyRunner:
    runner = StrategyRunner(
        db=world.db,
        settings=world.settings,
        adapter=world.adapter,
        mode=MODE,
        venue=world.engine.venue,
        clock=world.clock,
    )
    runner.check()
    return runner


def _service(world: World) -> EngineService:
    service = EngineService(
        db=world.db,
        settings=world.settings,
        engine=world.engine,
        pipeline=world.pipeline,
        commands=world.commands,
        reconciler=Reconciler(world.engine),
        rules=world.rules,
        health=world.health,
        lock=FakeLock(),
        clock=world.clock,
        strategies=StrategyRunner(
            db=world.db,
            settings=world.settings,
            adapter=world.adapter,
            mode=MODE,
            venue=world.engine.venue,
            clock=world.clock,
        ),
    )
    service.lock.acquire()
    service.start()
    return service


def _move_to(world: World, moment: datetime) -> None:
    world.clock.advance((moment - world.clock.now()).total_seconds())


def _run_until(world: World, service: EngineService, moment: datetime) -> None:
    """The engine running until ``moment``: a tick every 5 seconds around each bar close
    and before ``moment``; between them nothing happens, so the clock jumps."""
    near = timedelta(seconds=40)
    while world.clock.now() < moment:
        now = world.clock.now()
        previous = last_close(now, H4)
        following = previous + timedelta(seconds=H4.seconds)
        if now - previous > near and following - now > near:
            wake = min(moment, following - near) - timedelta(seconds=5)
            if wake > now:
                _move_to(world, wake)
        world.clock.advance(5)
        service.tick()


def _signals(world: World) -> list[SignalRecord]:
    with world.db.transaction() as s:
        return list(s.scalars(select(SignalRecord).order_by(SignalRecord.id)))


def _positions(world: World) -> list[Position]:
    with world.db.transaction() as s:
        return list(s.scalars(select(Position).order_by(Position.id)))


# ---------------------------------------------------------------------- the clock


def test_bars_close_on_the_utc_grid() -> None:
    moment = datetime(2026, 12, 3, 9, 59, 59, tzinfo=UTC)  # a Thursday
    assert last_close(moment, Timeframe.H1) == datetime(2026, 12, 3, 9, tzinfo=UTC)
    assert last_close(moment, H4) == datetime(2026, 12, 3, 8, tzinfo=UTC)
    assert last_close(moment, Timeframe.D1) == datetime(2026, 12, 3, tzinfo=UTC)
    assert last_close(moment, Timeframe.W1) == datetime(2026, 11, 30, tzinfo=UTC)  # Monday
    assert last_close(datetime(2026, 12, 3, 8, tzinfo=UTC), H4) == datetime(
        2026, 12, 3, 8, tzinfo=UTC
    )


# ---------------------------------------------------------------------- signals


def test_an_entry_on_the_bar_just_closed_becomes_one_buy(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY})
    _series(world, ETH, price="3000")
    runner = _runner(world)

    world.clock.advance(15)  # 08:00:20: the bar 04:00-08:00 is published
    runner.run()
    runner.run()  # the same bar again: nothing more

    [record] = _signals(world)
    assert record.external_id == "scripted:BTC/USDC:4h:20261203T080000Z:buy"
    assert (record.source, record.strategy, record.symbol) == ("internal", "scripted", BTC)
    assert (record.action, record.timeframe, record.signal_ts) == (Action.BUY, H4, at(8))
    assert (record.price, record.stop_loss) == (D("90000"), D("88200"))
    assert (record.take_profit, record.trailing_stop_pct) == (None, None)
    assert record.meta == {"kind": "scripted"}


def test_a_restart_cannot_send_the_same_signal_twice(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY})
    _series(world, ETH, price="3000")
    world.clock.advance(15)
    _runner(world).run()
    [first] = _signals(world)
    with world.db.transaction() as s:  # refused: no signal of the strategy waits any more
        s.execute(
            update(SignalRecord)
            .where(SignalRecord.id == first.id)
            .values(status=SignalStatus.REJECTED)
        )

    world.clock.advance(30)
    _runner(world).run()  # a new process computes the same bar

    assert [r.id for r in _signals(world)] == [first.id]


def test_no_buy_while_a_signal_of_the_strategy_waits(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY})
    _series(world, ETH, price="3000")
    waiting = world.store_signal(strategy="scripted", symbol=BTC)  # sent by hand, not done yet

    world.clock.advance(15)
    _runner(world).run()

    assert [r.id for r in _signals(world)] == [waiting]


def test_a_failed_read_of_the_bars_is_retried(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY})
    _series(world, ETH, price="3000")
    runner = _runner(world)
    world.exchange.fail_next("candles", ExchangeUnavailable("timeout"))

    world.clock.advance(15)
    runner.run()
    assert _signals(world) == []
    world.clock.advance(10)
    runner.run()  # not before the retry time
    assert _signals(world) == []
    world.clock.advance(5)
    runner.run()

    assert [r.action for r in _signals(world)] == [Action.BUY]


def test_the_entries_of_a_bar_computed_too_late_are_dropped(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, until=at(4))  # the exchange has not published the last bar yet
    _series(world, ETH, price="3000")
    runner = _runner(world)

    runner.run()  # 08:00:05: the bar closed at 04:00 is far too old, and not ours
    world.clock.advance(15)
    runner.run()  # 08:00:20: the bar closed at 08:00 is missing
    world.clock.advance(255)
    runner.run()  # 08:04:35: past max age (300 s) minus the safety margin (30 s)
    _series(world, BTC, {at(4): ENTRY})
    world.clock.advance(15)
    runner.run()

    assert _signals(world) == []
    late = messages.strategy_entries_dropped(MODE, "scripted", "4h", "03/12 09:00")
    assert world.notifications(Priority.WARNING) == [late]


def test_a_failing_strategy_does_not_stop_the_others(engine: Engine) -> None:
    def scripted(symbol: str) -> StrategySettings:
        return StrategySettings(enabled=True, kind="scripted", timeframes=[H4], symbols=[symbol])

    world = _world(engine, strategies={"alpha": scripted(BTC), "beta": scripted(ETH)})
    _series(world, BTC, {at(4): BOOM})
    _series(world, ETH, {at(4): ENTRY}, price="3000")
    runner = _runner(world)

    world.clock.advance(15)
    runner.run()

    assert [(r.strategy, r.symbol, r.action) for r in _signals(world)] == [
        ("beta", ETH, Action.BUY)
    ]
    assert world.notifications(Priority.CRITICAL) == [messages.strategy_failed(MODE, "alpha")]


def test_the_live_signal_is_the_backtest_signal(engine: Engine) -> None:
    """The bars the runner loads give the signal the backtests compute on the whole history."""
    world = _world(
        engine,
        strategies={
            "breakout": StrategySettings(
                enabled=True, kind="donchian_breakout", timeframes=[H4], symbols=[BTC]
            )
        },
    )
    rng = np.random.default_rng(7)
    n = 900
    close = 90_000 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    opened = np.concatenate([[90_000.0], close[:-1]])
    wick = np.abs(rng.normal(0, 0.01, n)) * close
    volume = rng.lognormal(3, 0.5, n)
    first = datetime(2026, 1, 1, tzinfo=UTC)
    candles = [
        Candle(
            first + timedelta(hours=4 * k),
            D(f"{opened[k]:.2f}"),
            D(f"{max(opened[k], close[k]) + wick[k]:.2f}"),
            D(f"{min(opened[k], close[k]) - wick[k]:.2f}"),
            D(f"{close[k]:.2f}"),
            D(f"{volume[k]:.4f}"),
        )
        for k in range(n)
    ]
    world.exchange.set_candles(BTC, H4, candles)
    strategy = build_strategy("donchian_breakout", {}, timeframe=H4, basket=[BTC])
    history = strategy.signals(BTC, LiveBars({(BTC, H4): frame_of(candles)}))
    entries = history.index[history["entry"] & (np.arange(n) >= 400)]
    assert len(entries) > 0
    opening = entries[-1].to_pydatetime()
    world.clock.current = opening + timedelta(hours=4, seconds=20)

    _runner(world).run()

    [record] = _signals(world)
    expected = history.loc[entries[-1]]
    assert record.signal_ts == opening + timedelta(hours=4)
    assert record.price is not None and record.stop_loss is not None
    assert float(record.price) == pytest.approx(expected["price"], rel=1e-11)
    assert float(record.stop_loss) == pytest.approx(expected["stop"], rel=1e-6)


# ---------------------------------------------------------------------- with the engine


def test_the_engine_trades_the_signals_of_a_strategy(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY, at(8): ENTRY, at(12): EXIT})
    _series(world, ETH, price="3000")
    service = _service(world)

    _run_until(world, service, at(8) + timedelta(seconds=30))
    [position] = _positions(world)
    assert (position.strategy, position.symbol) == ("scripted", BTC)
    assert position.status is PositionStatus.OPEN

    _run_until(world, service, at(12) + timedelta(seconds=30))  # an entry, but already in
    assert [r.action for r in _signals(world)] == [Action.BUY]

    _run_until(world, service, at(16) + timedelta(seconds=30))
    buy, close = _signals(world)
    assert close.external_id == "scripted:BTC/USDC:4h:20261203T160000Z:close"
    assert (close.action, close.signal_ts, close.meta) == (
        Action.CLOSE,
        at(16),
        {"kind": "scripted", "reason": "signal"},
    )
    assert (buy.status, close.status) == (SignalStatus.PROCESSED, SignalStatus.PROCESSED)
    [position] = _positions(world)
    assert position.status is PositionStatus.CLOSED


def test_a_position_held_for_max_bars_is_closed(engine: Engine) -> None:
    world = _world(engine, params={"max_bars": 2})
    _series(world, BTC, {at(4): ENTRY})
    _series(world, ETH, price="3000")
    service = _service(world)
    _run_until(world, service, at(8) + timedelta(seconds=30))

    _run_until(world, service, at(12) + timedelta(seconds=30))  # held for one bar
    assert [p.status for p in _positions(world)] == [PositionStatus.OPEN]
    _run_until(world, service, at(16) + timedelta(seconds=30))

    close = _signals(world)[-1]
    assert (close.action, close.meta["reason"]) == (Action.CLOSE, "max_bars")
    assert [p.status for p in _positions(world)] == [PositionStatus.CLOSED]


def test_a_strategy_switched_off_still_exits(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY, at(12): EXIT})
    _series(world, ETH, {at(8): ENTRY}, price="3000")
    service = _service(world)
    _run_until(world, service, at(8) + timedelta(seconds=30))
    with world.db.transaction() as s:  # /strategies from Telegram
        set_strategy_enabled(s, world.settings, "scripted", False, actor="test")

    _run_until(world, service, at(16) + timedelta(seconds=30))

    assert [(r.symbol, r.action) for r in _signals(world)] == [
        (BTC, Action.BUY),
        (BTC, Action.CLOSE),
    ]
    assert [p.status for p in _positions(world)] == [PositionStatus.CLOSED]


def test_an_exit_missed_while_the_engine_was_down_is_sent_after_the_restart(
    engine: Engine,
) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY, at(12): EXIT})
    _series(world, ETH, price="3000")
    service = _service(world)
    _run_until(world, service, at(8) + timedelta(seconds=30))
    service.stop()

    _move_to(world, at(18))  # down from 08:00 to 18:00: the exit at 16:00 was not read
    restarted = _service(world)
    world.clock.advance(5)
    restarted.tick()

    close = _signals(world)[-1]
    assert close.external_id == "scripted:BTC/USDC:4h:20261203T160000Z:close"
    assert close.signal_ts == at(18) + timedelta(seconds=5)  # dated when computed: fresh
    _run_until(world, restarted, at(18) + timedelta(seconds=30))
    assert world.signal_record(close.id).status is SignalStatus.PROCESSED
    assert [p.status for p in _positions(world)] == [PositionStatus.CLOSED]
    assert world.notifications(Priority.WARNING) == []  # a bar due while down: no message


def test_an_exit_whose_bar_arrives_late_is_still_sent(engine: Engine) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY}, until=at(12))
    _series(world, ETH, price="3000")
    service = _service(world)
    _run_until(world, service, at(8) + timedelta(seconds=30))
    _run_until(world, service, at(16) + timedelta(minutes=10))  # the bar 12:00-16:00 missing
    assert [r.action for r in _signals(world)] == [Action.BUY]

    _series(world, BTC, {at(4): ENTRY, at(12): EXIT})  # published 10 minutes late
    _run_until(world, service, at(16) + timedelta(minutes=10, seconds=30))

    close = _signals(world)[-1]
    assert (close.action, close.status) == (Action.CLOSE, SignalStatus.PROCESSED)
    assert close.signal_ts > at(16) + timedelta(minutes=10)  # dated when computed
    assert [p.status for p in _positions(world)] == [PositionStatus.CLOSED]
    late = messages.strategy_entries_dropped(MODE, "scripted", "4h", "03/12 17:00")
    assert world.notifications(Priority.WARNING) == [late]


def test_a_close_that_failed_is_sent_again_at_the_next_bar(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(engine)
    _series(world, BTC, {at(4): ENTRY}, until=at(12))
    _series(world, ETH, price="3000")
    service = _service(world)
    _run_until(world, service, at(8) + timedelta(seconds=30))
    _run_until(world, service, at(16) + timedelta(minutes=10))
    _series(world, BTC, {at(4): ENTRY, at(12): EXIT})  # the exit bar, published late
    close = world.risk._close
    failures: list[int] = []

    def fails_once(*args: Any, **kwargs: Any) -> int:
        if not failures:
            failures.append(1)
            raise RuntimeError("a bug in the close")
        return close(*args, **kwargs)

    monkeypatch.setattr(world.risk, "_close", fails_once)
    _run_until(world, service, at(16) + timedelta(minutes=10, seconds=30))
    [_buy, failed] = _signals(world)
    assert (failed.action, failed.status) == (Action.CLOSE, SignalStatus.ERROR)
    assert [p.status for p in _positions(world)] == [PositionStatus.OPEN]  # behind its stop

    # Same content as the failed one, less than 4 hours later: still not a duplicate.
    _run_until(world, service, at(20) + timedelta(seconds=30))

    again = _signals(world)[-1]
    assert again.external_id == "scripted:BTC/USDC:4h:20261203T200000Z:close"
    assert again.received_at - failed.received_at < timedelta(hours=4)
    assert (again.status, again.status_reason) == (SignalStatus.PROCESSED, None)
    assert [p.status for p in _positions(world)] == [PositionStatus.CLOSED]


# ---------------------------------------------------------------------- startup


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        (
            {"strategies": {"x": StrategySettings(enabled=True, kind="magic", timeframes=[H4])}},
            "strategie: strategy x: unknown strategy kind 'magic'",
        ),
        ({"params": {"stop_pct": "a lot"}}, "strategie: strategy scripted: "),
        (
            {"sources": {"internal": SourceSettings(enabled=False)}},
            "strategia scripted: la sorgente internal è spenta",
        ),
        (
            {"sources": {"internal": SourceSettings(enabled=True, max_age_seconds=30)}},
            "max_age_seconds deve essere almeno 60",
        ),
    ],
)
def test_a_wrong_strategy_refuses_the_start(
    engine: Engine, overrides: dict[str, Any], reason: str
) -> None:
    world = _world(engine, **overrides)

    with pytest.raises(StartupRefused, match=reason):
        _service(world)


def test_a_strategy_switched_off_needs_no_internal_source(engine: Engine) -> None:
    world = _world(engine, enabled=False, sources={"internal": SourceSettings(enabled=False)})

    assert sorted(_runner(world).strategies) == ["scripted"]
