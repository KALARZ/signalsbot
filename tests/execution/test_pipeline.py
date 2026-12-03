"""From a stored signal to a protected position (and back), through validator, Risk
Manager and engine, on the simulated exchange and both databases."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from ksb.core.enums import (
    CloseReason,
    OrderRole,
    OrderStatus,
    PositionStatus,
    Priority,
    SignalStatus,
)
from ksb.db.models import Position, RiskDecision
from ksb.db.session import system_state
from ksb.execution.adapters.base import ExchangeUnavailable
from ksb.execution.reconcile import Reconciler
from ksb.risk.manager import Gate
from tests.support.factories import BTC, ETH
from tests.support.world import World

D = Decimal
GATE = Gate()


def _run(world: World) -> int:
    return world.pipeline.run(GATE, world.settings.risk_limits)


def _only_position(world: World) -> Position:
    with world.db.transaction() as s:
        [position] = s.query(Position).all()
        return position


def test_buy_signal_becomes_a_protected_position(world: World) -> None:
    record_id = world.store_signal(take_profit="93600")

    assert _run(world) == 1
    assert _run(world) == 0  # decided once

    record = world.signal_record(record_id)
    assert record.status is SignalStatus.PROCESSED
    position = _only_position(world)
    assert (position.status, position.open_signal_id) == (PositionStatus.OPEN, record_id)
    [entry] = world.orders(position.id, OrderRole.ENTRY)
    assert (entry.quantity, entry.price, entry.status) == (
        D("0.03316"),
        D("90450"),
        OrderStatus.FILLED,
    )
    assert position.quantity == D("0.03312684")  # 0.1% commission paid in BTC
    stops = world.orders(position.id, OrderRole.STOP_LOSS)
    assert [(o.quantity, o.status) for o in stops] == [(D("0.03312"), OrderStatus.OPEN)]
    assert world.engine.is_protected(position.id)


def test_close_signal_closes_the_position(world: World) -> None:
    world.store_signal(take_profit="93600")
    _run(world)
    close_id = world.store_signal(action="close")

    assert _run(world) == 1

    position = _only_position(world)
    assert (position.status, position.close_reason) == (PositionStatus.CLOSED, CloseReason.SIGNAL)
    assert position.close_signal_id == close_id
    assert world.active_on_exchange(BTC) == []
    assert world.signal_record(close_id).status is SignalStatus.PROCESSED


def test_paused_bot_refuses_entries_but_still_closes(world: World) -> None:
    world.store_signal()
    _run(world)
    with world.db.transaction() as s:
        system_state(s).paused = True
    entry_id = world.store_signal(symbol="ETH/USDC", price="3000", stop_loss="2940")
    close_id = world.store_signal(action="close")

    assert _run(world) == 2

    refused = world.signal_record(entry_id)
    assert (refused.status, refused.status_reason) == (SignalStatus.REJECTED, "bot in pausa")
    assert world.signal_record(close_id).status is SignalStatus.PROCESSED
    assert _only_position(world).status is PositionStatus.CLOSED


def test_rejections_are_saved_and_notified_once_per_kind(world: World) -> None:
    first = world.store_signal(age=400, signal_id="a")
    second = world.store_signal(age=400, signal_id="b")

    assert _run(world) == 2

    for record_id in (first, second):
        record = world.signal_record(record_id)
        assert (record.status, record.status_reason) == (
            SignalStatus.REJECTED,
            "segnale vecchio di 400 s",
        )
    rejected = [b for b in world.notifications(Priority.INFO) if "scartato" in b]
    assert len(rejected) == 1  # the second one is in the database, not on the phone


def test_signal_waits_while_prices_cannot_be_read(world: World) -> None:
    record_id = world.store_signal()
    world.exchange.fail_next("quote", ExchangeUnavailable("timeout"))

    assert _run(world) == 0
    assert world.signal_record(record_id).status is SignalStatus.RECEIVED

    assert _run(world) == 1
    assert world.signal_record(record_id).status is SignalStatus.PROCESSED


def test_database_refusing_a_second_position_is_a_clean_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.store_signal()
    _run(world)
    placed = world.exchange.count("place")

    def skip(*_args: Any, **_kwargs: Any) -> None:
        return None  # as if another process had opened the slot after the check

    monkeypatch.setattr(world.risk, "_check_symbol", skip)
    record_id = world.store_signal(signal_id="again", price="90010")

    assert _run(world) == 1

    record = world.signal_record(record_id)
    assert (record.status, record.status_reason) == (
        SignalStatus.REJECTED,
        "c'è già una posizione della strategia",
    )
    assert world.exchange.count("place") == placed
    with world.db.transaction() as s:
        decisions = s.query(RiskDecision).filter(RiskDecision.signal_id == record_id).all()
        assert [d.approved for d in decisions] == [False]
        assert s.query(Position).count() == 1
    # I2 should be impossible: an alarm, not a routine "rejected" message.
    [alarm] = world.notifications(Priority.CRITICAL)
    assert "secondo ingresso sullo stesso slot" in alarm
    assert not [b for b in world.notifications(Priority.INFO) if "scartato" in b]


def test_any_other_integrity_error_is_a_fault_not_a_taken_slot(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise IntegrityError("INSERT", None, Exception("check constraint violated"))

    monkeypatch.setattr(world.risk, "decide", broken)
    record_id = world.store_signal()

    assert _run(world) == 1

    assert world.signal_record(record_id).status is SignalStatus.ERROR
    assert world.notifications(Priority.CRITICAL) == []
    [warning] = world.notifications(Priority.WARNING)
    assert "errore interno" in warning


# ---------------------------------------------------------------------- failures


def _boom(*_args: Any, **_kwargs: Any) -> None:
    raise RuntimeError("bug")


def test_a_faulty_signal_does_not_hold_up_the_ones_behind_it(world: World) -> None:
    # A configured symbol the exchange does not list (a typo, a delisting).
    del world.exchange.rules[ETH]
    del world.rules._rules[ETH]
    faulty = world.store_signal(symbol=ETH, price="3000", stop_loss="2940")
    behind = world.store_signal()

    assert _run(world) == 2

    record = world.signal_record(faulty)
    assert (record.status, record.status_reason) == (SignalStatus.ERROR, "errore interno")
    assert world.signal_record(behind).status is SignalStatus.PROCESSED
    assert _only_position(world).symbol == BTC
    [warning] = world.notifications(Priority.WARNING)
    assert "errore interno. Nessun ordine inviato" in warning
    assert not world.pipeline.reconcile_needed


def test_a_close_signal_that_fails_is_an_alarm(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.store_signal()
    _run(world)
    monkeypatch.setattr(world.risk, "_close", _boom)
    close_id = world.store_signal(action="close")

    assert _run(world) == 1

    assert world.signal_record(close_id).status is SignalStatus.ERROR
    assert _only_position(world).status is PositionStatus.OPEN  # still behind its stop
    [alarm] = world.notifications(Priority.CRITICAL)
    assert "resta aperta con il suo stop" in alarm


def test_engine_failing_after_the_fill_is_repaired_by_reconciliation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_id = world.store_signal()
    monkeypatch.setattr(world.engine, "protect", _boom)  # filled, then the stop never sent

    assert _run(world) == 1

    assert world.signal_record(record_id).status is SignalStatus.ERROR
    position = _only_position(world)
    assert position.status is PositionStatus.OPEN
    assert not world.engine.is_protected(position.id)
    [alarm] = world.notifications(Priority.CRITICAL)
    assert "l'ordine potrebbe essere partito" in alarm
    assert world.pipeline.reconcile_needed

    monkeypatch.undo()
    report = Reconciler(world.engine).run()

    assert report.complete
    assert world.engine.is_protected(position.id)
    [entry] = world.orders(position.id, OrderRole.ENTRY)
    assert entry.attempts == 1
    assert world.exchange.count("place") == 2  # the entry once, then the stop


def test_after_an_unsure_order_the_rest_of_the_batch_waits_for_reconciliation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.store_signal()
    behind = world.store_signal(symbol=ETH, price="3000", stop_loss="2940")
    monkeypatch.setattr(world.engine, "protect", _boom)

    assert _run(world) == 1

    assert world.signal_record(first).status is SignalStatus.ERROR
    assert world.signal_record(behind).status is SignalStatus.RECEIVED
    assert world.exchange.count("place") == 1  # only the first entry


def test_the_gate_is_asked_again_before_each_signal(world: World) -> None:
    first = world.store_signal()
    second = world.store_signal(symbol=ETH, price="3000", stop_loss="2940")
    gates = iter([Gate(), Gate(exchange_ok=False)])

    assert world.pipeline.run(lambda: next(gates), world.settings.risk_limits) == 2

    assert world.signal_record(first).status is SignalStatus.PROCESSED
    assert world.signal_record(second).status_reason == "troppi errori dall'exchange"


def test_an_unreachable_database_stops_the_pass_and_keeps_the_signal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_id = world.store_signal()

    def down(*_args: Any, **_kwargs: Any) -> None:
        raise OperationalError("SELECT 1", None, Exception("connection refused"))

    monkeypatch.setattr(world.risk, "decide", down)

    with pytest.raises(OperationalError):
        _run(world)

    assert world.signal_record(record_id).status is SignalStatus.RECEIVED
    monkeypatch.undo()
    assert _run(world) == 1


def test_trading_rules_unreadable_leave_the_signal_for_the_next_pass(world: World) -> None:
    del world.rules._rules[ETH]  # not loaded yet, and the exchange does not answer
    world.exchange.fail_next("rules", ExchangeUnavailable("timeout"))
    record_id = world.store_signal(symbol=ETH, price="3000", stop_loss="2940")

    assert _run(world) == 0
    assert world.signal_record(record_id).status is SignalStatus.RECEIVED

    assert _run(world) == 1
    assert world.signal_record(record_id).status is SignalStatus.PROCESSED
