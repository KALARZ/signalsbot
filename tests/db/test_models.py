"""Schema behaviour on SQLite and PostgreSQL: exact values and database-enforced invariants."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from ksb.core.enums import (
    CapitalEventKind,
    CloseReason,
    Mode,
    OrderRole,
    OrderSide,
    OrderType,
    PositionSide,
    PositionStatus,
    TimeInForce,
)
from ksb.core.ids import client_order_id
from ksb.core.signal import Signal
from ksb.core.timeutil import utcnow
from ksb.db.models import (
    Base,
    CapitalEvent,
    Fill,
    Order,
    Position,
    RiskDecision,
    SignalRecord,
    SystemState,
)

EXPECTED_TABLES = {
    "signals",
    "risk_decisions",
    "positions",
    "orders",
    "fills",
    "equity_snapshots",
    "capital_events",
    "system_state",
    "commands",
    "notifications",
    "events",
    "heartbeats",
    "runtime_settings",
}

BUY = {
    "signal_id": "trend_ema_adx:BTC/USDC:4h:20261203T080000Z:buy",
    "source": "internal",
    "strategy": "trend_ema_adx",
    "symbol": "BTC/USDC",
    "action": "buy",
    "price": "90000.10",
    "stop_loss": "88200",
    "take_profit": "93600",
    "trailing_stop_pct": "2.5",
    "timeframe": "4h",
    "timestamp": "2026-12-03T08:00:00Z",
    "expires_at": "2026-12-03T08:10:00Z",
    "metadata": {"adx": 27.4, "trend": "up", "confirmed": True},
}


def make_position(**overrides: Any) -> Position:
    fields: dict[str, Any] = {
        "mode": Mode.PAPER,
        "venue": "binance",
        "strategy": "trend_ema_adx",
        "symbol": "BTC/USDC",
        "side": PositionSide.LONG,
        "status": PositionStatus.OPEN,
        "quantity": Decimal("0.01"),
    }
    fields.update(overrides)
    return Position(**fields)


def make_order(position: Position, **overrides: Any) -> Order:
    fields: dict[str, Any] = {
        "mode": Mode.PAPER,
        "venue": "binance",
        "symbol": "BTC/USDC",
        "client_order_id": client_order_id(Mode.PAPER, OrderRole.ENTRY),
        "position_id": position.id,
        "role": OrderRole.ENTRY,
        "side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "time_in_force": TimeInForce.IOC,
        "quantity": Decimal("0.01"),
        "price": Decimal("90450"),
    }
    fields.update(overrides)
    return Order(**fields)


def make_fill(order: Order, **overrides: Any) -> Fill:
    fields: dict[str, Any] = {
        "mode": Mode.PAPER,
        "venue": "binance",
        "symbol": "BTC/USDC",
        "order_id": order.id,
        "exchange_trade_id": "1001",
        "price": Decimal("90010.5"),
        "quantity": Decimal("0.01"),
        "quote_quantity": Decimal("900.105"),
        "fee": Decimal("0.00001"),
        "fee_asset": "BTC",
        "is_maker": False,
        "filled_at": utcnow(),
    }
    fields.update(overrides)
    return Fill(**fields)


def add_position(session: Session, **overrides: Any) -> Position:
    position = make_position(**overrides)
    session.add(position)
    session.commit()
    return position


def capital_event(amount: Any, ts: Any = None) -> CapitalEvent:
    return CapitalEvent(
        mode=Mode.PAPER,
        kind=CapitalEventKind.DEPOSIT,
        amount=amount,
        asset="USDC",
        actor="test",
        ts=utcnow() if ts is None else ts,
    )


def test_all_tables_are_created(engine: Engine) -> None:
    assert set(inspect(engine).get_table_names()) == EXPECTED_TABLES
    assert set(Base.metadata.tables) == EXPECTED_TABLES


@pytest.mark.parametrize(
    "value",
    [
        "0.000000000000000001",
        "12345678901234567890.123456789012345678",
        "-42.5",
        "100",
        "0",
    ],
)
def test_decimals_round_trip_exactly(session: Session, value: str) -> None:
    session.add(capital_event(Decimal(value)))
    session.commit()
    session.expunge_all()
    stored = session.scalars(select(CapitalEvent)).one()
    assert stored.amount == Decimal(value)
    assert isinstance(stored.amount, Decimal)


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (Decimal("0.0000000000000000001"), ValueError),  # 19 decimal places
        (Decimal("123456789012345678901"), ValueError),  # 21 integer digits
        (Decimal("NaN"), ValueError),
        (0.1, TypeError),  # floats never reach the database
        (True, TypeError),
    ],
)
def test_values_that_do_not_fit_are_rejected_not_rounded(
    session: Session, value: Any, error: type[Exception]
) -> None:
    session.add(capital_event(value))
    with pytest.raises(StatementError) as excinfo:
        session.commit()
    assert isinstance(excinfo.value.orig, error)


def test_datetimes_are_stored_as_utc(session: Session) -> None:
    rome_winter = timezone(timedelta(hours=1))
    local = datetime(2026, 12, 3, 9, 30, tzinfo=rome_winter)
    session.add(capital_event(Decimal(1), ts=local))
    session.commit()
    session.expunge_all()
    stored = session.scalars(select(CapitalEvent)).one()
    assert stored.ts == local
    assert stored.ts.utcoffset() == timedelta(0)


def test_naive_datetimes_are_rejected(session: Session) -> None:
    session.add(capital_event(Decimal(1), ts=datetime(2026, 12, 3, 9, 30)))  # noqa: DTZ001
    with pytest.raises(StatementError) as excinfo:
        session.commit()
    assert isinstance(excinfo.value.orig, ValueError)


def test_signal_survives_the_database_round_trip(session: Session) -> None:
    signal = Signal.model_validate(BUY)
    session.add(SignalRecord.from_signal(signal, Mode.PAPER, raw_payload={"source": "test"}))
    session.commit()
    session.expunge_all()
    record = session.scalars(select(SignalRecord)).one()
    rebuilt = record.to_signal()
    assert rebuilt == signal
    assert record.dedup_key == signal.dedup_key
    assert record.fingerprint == signal.fingerprint


def test_same_signal_is_stored_once(session: Session) -> None:
    signal = Signal.model_validate(BUY)
    session.add(SignalRecord.from_signal(signal, Mode.PAPER))
    session.commit()
    session.add(SignalRecord.from_signal(signal, Mode.PAPER))
    with pytest.raises(IntegrityError):
        session.commit()


def test_one_active_position_per_strategy_and_symbol(session: Session) -> None:
    first = add_position(session)
    session.add(make_position(status=PositionStatus.OPENING))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()

    # Other modes and other strategies use separate slots.
    add_position(session, mode=Mode.TESTNET)
    add_position(session, strategy="breakout_donchian")

    # Once closed, the slot is free again.
    first.status = PositionStatus.CLOSED
    first.closed_at = utcnow()
    first.close_reason = CloseReason.TAKE_PROFIT
    session.commit()
    add_position(session, status=PositionStatus.OPENING)


def test_closed_position_needs_a_close_time(session: Session) -> None:
    session.add(make_position(status=PositionStatus.CLOSED))
    with pytest.raises(IntegrityError):
        session.commit()


def test_client_order_id_is_unique(session: Session) -> None:
    position = add_position(session)
    order = make_order(position)
    session.add(order)
    session.commit()
    session.add(make_order(position, client_order_id=order.client_order_id))
    with pytest.raises(IntegrityError):
        session.commit()


def test_a_trade_is_recorded_once(session: Session) -> None:
    position = add_position(session)
    order = make_order(position)
    session.add(order)
    session.commit()
    session.add(make_fill(order))
    session.commit()
    session.add(make_fill(order, symbol="ETH/USDC"))  # same trade id on another symbol: fine
    session.commit()
    session.add(make_fill(order))
    with pytest.raises(IntegrityError):
        session.commit()


def test_order_requires_an_existing_position(session: Session) -> None:
    orphan = make_order(make_position())
    orphan.position_id = 999_999
    session.add(orphan)
    with pytest.raises(IntegrityError):
        session.commit()


def test_risk_decision_needs_an_origin(session: Session) -> None:
    session.add(
        RiskDecision(mode=Mode.PAPER, approved=False, checks=[], inputs={}, config_hash="x")
    )
    with pytest.raises(IntegrityError):
        session.commit()


def test_enum_values_are_checked_by_the_database(session: Session) -> None:
    with pytest.raises(IntegrityError):
        session.execute(
            text(
                "INSERT INTO capital_events (mode, ts, kind, amount, asset, actor) "
                "VALUES ('paper', '2026-12-03 08:00:00', 'gift', '1', 'USDC', 'test')"
            )
        )


def test_numeric_checks_on_postgresql(session: Session, engine: Engine) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("numeric CHECK constraints are PostgreSQL-only")
    position = add_position(session)
    session.add(make_order(position, quantity=Decimal("-1")))
    with pytest.raises(IntegrityError):
        session.commit()


def test_system_state_is_a_singleton(session: Session) -> None:
    session.add(SystemState())
    session.commit()
    session.add(SystemState(id=2))
    with pytest.raises(IntegrityError):
        session.commit()


def test_entries_allowed_reflects_every_blocker() -> None:
    now = utcnow()
    state = SystemState(paused=False, locked=False, halted_until=None)
    assert state.entries_allowed(now)
    state.halted_until = now + timedelta(hours=1)
    assert not state.entries_allowed(now)
    assert state.entries_allowed(now + timedelta(hours=1))
    state.halted_until = None
    state.paused = True
    assert not state.entries_allowed(now)
    state.paused = False
    state.locked = True
    assert not state.entries_allowed(now)


def test_concurrent_updates_are_detected(engine: Engine) -> None:
    with Session(engine) as setup:
        setup.add(SystemState())
        setup.commit()
    with Session(engine) as telegram, Session(engine) as guardian:
        seen_by_telegram = telegram.get(SystemState, 1)
        seen_by_guardian = guardian.get(SystemState, 1)
        assert seen_by_telegram is not None
        assert seen_by_guardian is not None
        seen_by_telegram.paused = True
        seen_by_telegram.updated_by = "telegram:1"
        telegram.commit()
        seen_by_guardian.locked = True
        with pytest.raises(StaleDataError):
            guardian.commit()


def test_new_rows_get_utc_timestamps(session: Session) -> None:
    before = datetime.now(UTC)
    position = add_position(session)
    assert position.created_at >= before
    assert position.created_at.utcoffset() == timedelta(0)
    assert position.version == 1
