"""Engine service: startup, the pass, failures and the kill switch, on both databases."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ksb.core.enums import (
    CommandName,
    Mode,
    OrderStatus,
    PositionStatus,
    Priority,
    SignalStatus,
)
from ksb.db.models import (
    CapitalEvent,
    Command,
    EquitySnapshot,
    Heartbeat,
    Order,
    Position,
    SignalRecord,
)
from ksb.db.session import system_state
from ksb.execution.adapters.base import ExchangeUnavailable
from ksb.execution.reconcile import Reconciler
from ksb.runtime.engine import EngineService
from ksb.runtime.errors import LockLost, ModeChanged, StartupRefused
from tests.support.factories import BTC, ETH
from tests.support.world import World

D = Decimal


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


def _service(world: World, **kwargs: Any) -> EngineService:
    options: dict[str, Any] = {
        "db": world.db,
        "settings": world.settings,
        "engine": world.engine,
        "pipeline": world.pipeline,
        "commands": world.commands,
        "reconciler": Reconciler(world.engine),
        "rules": world.rules,
        "health": world.health,
        "lock": FakeLock(),
        "clock": world.clock,
    }
    options.update(kwargs)
    service = EngineService(**options)
    service.lock.acquire()
    return service


def _started(world: World) -> EngineService:
    service = _service(world)
    service.start()
    return service


def _pass(world: World, service: EngineService, seconds: float = 2) -> None:
    world.clock.advance(seconds)
    service.tick()


def _heartbeat(world: World) -> Heartbeat:
    with world.db.transaction() as s:
        return s.get_one(Heartbeat, "engine")


def _set_mode(world: World, mode: Mode) -> None:
    with world.db.transaction() as s:
        system_state(s).mode = mode


# ---------------------------------------------------------------------- startup


def test_startup_reconciles_then_the_engine_runs(world: World) -> None:
    service = _started(world)

    assert service.reconciled
    _pass(world, service)
    heartbeat = _heartbeat(world)
    assert (heartbeat.status, heartbeat.details["reconciled"]) == ("running", True)


def test_a_key_with_too_many_permissions_stops_the_start(world: World) -> None:
    def unsafe() -> None:
        raise StartupRefused("chiave API di Binance non sicura per il live: prelievi")

    service = _service(world, key_check=unsafe)

    with pytest.raises(StartupRefused, match="prelievi"):
        service.start()
    assert service.started_at is None


def test_a_key_that_cannot_be_checked_is_reported_and_the_engine_starts(world: World) -> None:
    checks: list[str] = []

    def no_answer() -> None:
        checks.append("asked")
        raise ExchangeUnavailable("Binance HTTP 503")

    service = _service(world, key_check=no_answer)
    service.start()

    assert checks == ["asked"] and service.started_at is not None
    [warning] = [b for b in world.notifications(Priority.WARNING) if "permessi" in b]
    assert "Binance HTTP 503" in warning


def test_a_safe_key_starts_the_engine_quietly(world: World) -> None:
    checks: list[str] = []
    service = _service(world, key_check=lambda: checks.append("ok"))

    service.start()

    assert checks == ["ok"] and service.started_at is not None
    assert world.notifications(Priority.WARNING) == []


def test_a_mode_different_from_the_database_is_refused_and_reported(world: World) -> None:
    _set_mode(world, Mode.TESTNET)
    service = _service(world)

    with pytest.raises(StartupRefused, match="testnet"):
        service.run()

    [alarm] = world.notifications(Priority.CRITICAL)
    assert "Engine non avviato" in alarm
    assert not service.lock.held()


def test_a_configured_symbol_the_exchange_does_not_list_is_refused(world: World) -> None:
    del world.exchange.rules[ETH]
    del world.rules._rules[ETH]

    with pytest.raises(StartupRefused, match=ETH):
        _service(world).start()


def test_first_paper_run_records_the_simulated_capital_once(world: World) -> None:
    with world.db.transaction() as s:
        s.execute(delete(CapitalEvent))

    _service(world, paper_capital=D("5000")).start()
    _service(world, paper_capital=D("5000")).start()

    with world.db.transaction() as s:
        events = s.query(CapitalEvent).all()
        assert [(e.mode, e.amount, e.actor) for e in events] == [(Mode.PAPER, D("5000"), "engine")]


# ---------------------------------------------------------------------- reconciliation gate


def test_no_entries_until_a_reconciliation_completes(world: World) -> None:
    world.exchange.fail_next("open_orders", ExchangeUnavailable("timeout"))
    service = _started(world)
    assert not service.reconciled
    refused = world.store_signal()

    _pass(world, service)

    record = world.signal_record(refused)
    assert (record.status, record.status_reason) == (
        SignalStatus.REJECTED,
        "riconciliazione non ancora completata",
    )
    _pass(world, service, 60)  # the next reconciliation completes
    assert service.reconciled
    accepted = world.store_signal(symbol=ETH, price="3000", stop_loss="2940")
    _pass(world, service)
    assert world.signal_record(accepted).status is SignalStatus.PROCESSED


def test_a_reconciliation_incomplete_for_five_minutes_is_reported_once(world: World) -> None:
    world.exchange.fail_next("open_orders", ExchangeUnavailable("timeout"), times=100)
    service = _started(world)

    for _ in range(6):
        _pass(world, service, 60)

    warnings = [b for b in world.notifications(Priority.WARNING) if "incompleta" in b]
    assert len(warnings) == 1
    assert "ordini aperti non leggibili" in warnings[0]


def test_an_order_of_unknown_outcome_brings_the_reconciliation_forward(world: World) -> None:
    service = _started(world)
    runs: list[bool] = []
    original = service.reconciler.run

    def counted(*, startup: bool = False) -> Any:
        runs.append(startup)
        return original(startup=startup)

    service.reconciler.run = counted  # type: ignore[method-assign]
    _pass(world, service)
    assert runs == []  # the startup one was 2 s ago
    position_id = world.prepare_entry()
    with world.db.transaction() as s:
        [entry] = s.query(Order).filter(Order.position_id == position_id).all()
        entry.status = OrderStatus.UNKNOWN

    _pass(world, service, 15)

    assert runs == [False]


# ---------------------------------------------------------------------- failures


def test_a_failed_order_step_holds_entries_until_the_books_are_checked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _started(world)

    def broken() -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(world.engine, "poll", broken)
    _pass(world, service)

    assert not service.reconciled
    [alarm] = world.notifications(Priority.CRITICAL)
    assert "controllo degli ordini" in alarm
    assert "Nuovi ingressi sospesi" in alarm

    monkeypatch.undo()
    _pass(world, service)  # reconciles first, without waiting for the minute
    assert service.reconciled


def test_a_failure_after_the_fill_is_repaired_in_the_same_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _started(world)
    original = world.engine.protect
    calls: list[int] = []

    def fails_once(position_id: int, **kwargs: Any) -> Any:
        calls.append(position_id)
        if len(calls) == 1:
            raise RuntimeError("bug")
        return original(position_id, **kwargs)

    monkeypatch.setattr(world.engine, "protect", fails_once)
    world.store_signal()

    _pass(world, service)

    with world.db.transaction() as s:
        [position] = s.query(Position).all()
    assert position.status is PositionStatus.OPEN
    assert world.engine.is_protected(position.id)
    assert not world.pipeline.reconcile_needed


def test_an_unreachable_database_skips_the_pass_and_reconciles_first_when_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _started(world)

    @contextmanager
    def down() -> Iterator[Session]:
        raise OperationalError("SELECT 1", None, Exception("connection refused"))
        yield  # pragma: no cover

    original: Callable[[], Any] = world.db.transaction
    monkeypatch.setattr(world.db, "transaction", down)
    _pass(world, service)  # does not raise
    assert not service.reconciled

    monkeypatch.setattr(world.db, "transaction", original)
    _pass(world, service)
    assert service.reconciled


def test_a_changed_mode_stops_the_engine(world: World) -> None:
    service = _started(world)
    _set_mode(world, Mode.TESTNET)

    with pytest.raises(ModeChanged):
        _pass(world, service)


def test_a_lost_lock_stops_the_engine_before_anything_else(world: World) -> None:
    service = _started(world)
    world.store_signal()
    service.lock.release()

    with pytest.raises(LockLost):
        _pass(world, service)

    assert world.exchange.count("place") == 0


# ---------------------------------------------------------------------- equity and alerts


def test_a_daily_loss_beyond_the_limit_trips_the_kill_switch(world: World) -> None:
    world.add_snapshot(ago=timedelta(hours=25), equity="10400")  # 10000 now: -3.8%
    service = _started(world)

    _pass(world, service)

    with world.db.transaction() as s:
        state = system_state(s)
        assert state.halt_reason == "daily"
        assert state.halted_until == world.clock.now() + timedelta(hours=24)
    [alarm] = world.notifications(Priority.CRITICAL)
    assert "KILL SWITCH (perdita su 24 ore" in alarm
    record_id = world.store_signal()
    _pass(world, service)
    assert world.signal_record(record_id).status_reason is not None
    assert "kill switch attivo" in (world.signal_record(record_id).status_reason or "")


def test_a_drawdown_beyond_the_limit_locks_the_bot(world: World) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="12000")  # -16.7%
    service = _started(world)

    _pass(world, service)

    with world.db.transaction() as s:
        assert system_state(s).locked
    [alarm] = world.notifications(Priority.CRITICAL)
    assert "sblocco solo manuale" in alarm


def test_flat_within_half_a_trade_of_the_drawdown_floor_the_engine_locks_the_bot(
    world: World,
) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="11740")  # 21 above
    service = _started(world)

    _pass(world, service)

    with world.db.transaction() as s:
        assert system_state(s).locked
    [alarm] = world.notifications(Priority.CRITICAL)
    assert "KILL SWITCH (drawdown a meno di mezzo trade dal limite, -14,82%)" in alarm


def test_equity_snapshots_every_five_minutes(world: World) -> None:
    service = _started(world)

    for _ in range(4):
        _pass(world, service, 100)

    with world.db.transaction() as s:
        sources = [row.source for row in s.query(EquitySnapshot).all()]
    assert sources == ["engine", "engine"]  # at 100 s and at 400 s


def test_exchange_errors_open_the_breaker_and_are_reported(world: World) -> None:
    service = _started(world)
    world.exchange.fail_next("quote", ExchangeUnavailable("timeout"), times=5)
    for _ in range(5):
        with pytest.raises(ExchangeUnavailable):
            world.adapter.fetch_quote(BTC)

    record_id = world.store_signal(symbol=ETH, price="3000", stop_loss="2940")
    _pass(world, service)

    [warning] = [b for b in world.notifications(Priority.WARNING) if "errori consecutivi" in b]
    assert "15 minuti" in warning
    assert world.signal_record(record_id).status_reason == "troppi errori dall'exchange"


# ---------------------------------------------------------------------- process


def test_the_loop_runs_until_stopped(world: World) -> None:
    fast = world.settings.execution.model_copy(update={"signal_poll_seconds": 0.01})
    service = _service(world, settings=world.settings.model_copy(update={"execution": fast}))
    service.lock.release()
    worker = threading.Thread(target=service.run)

    worker.start()
    world.store_signal()
    for _ in range(500):
        if world.exchange.count("place") > 0:
            break
        threading.Event().wait(0.01)
    service.stop()
    worker.join(timeout=5)

    assert not worker.is_alive()
    assert world.exchange.count("place") >= 1  # the signal went through the real loop
    assert _heartbeat(world).status == "stopped"
    assert not service.lock.held()


# ---------------------------------------------------------------------- commands


def test_a_mode_command_stops_the_engine_to_rebuild_it(world: World) -> None:
    service = _started(world)
    with world.db.transaction() as s:
        s.add(
            Command(
                user_id=1,
                chat_id=1,
                name=CommandName.MODE.value,
                args={"target": "testnet"},
                expires_at=world.clock.now() + timedelta(seconds=60),
            )
        )

    with pytest.raises(ModeChanged, match="paper → testnet"):
        _pass(world, service)


def test_commands_run_before_the_signals(world: World) -> None:
    service = _started(world)
    world.open_position()
    with world.db.transaction() as s:
        for record in s.scalars(select(SignalRecord)):  # the entry's signal: already acted on
            record.status = SignalStatus.PROCESSED
        s.add(
            Command(
                user_id=1,
                chat_id=1,
                name=CommandName.CLOSE_ALL.value,
                expires_at=world.clock.now() + timedelta(seconds=60),
            )
        )
    signal_id = world.store_signal(symbol=BTC, action="close")

    _pass(world, service)

    record = world.signal_record(signal_id)
    assert record.status is SignalStatus.REJECTED  # the position was already closed
