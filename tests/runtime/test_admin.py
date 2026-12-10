"""Operator actions: mode change, capital, manual signals and status, on both databases."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, select

from ksb.core.enums import (
    Action,
    CapitalEventKind,
    EntryOrderType,
    Mode,
    OrderRole,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    PositionStatus,
    SignalStatus,
    Timeframe,
)
from ksb.core.ids import client_order_id
from ksb.db.models import CapitalEvent, Event, Heartbeat, Order, Position, SignalRecord
from ksb.db.session import Database, system_state
from ksb.portfolio.equity import book_cash, value_portfolio
from ksb.risk.manager import Gate
from ksb.runtime import admin
from tests.support import factories
from tests.support.clock import FakeClock
from tests.support.world import World

D = Decimal
USDC = "USDC"


@pytest.fixture
def db(engine: Engine) -> Database:
    database = Database(engine)
    database.create_schema()
    return database


def _set_mode(db: Database, mode: Mode) -> None:
    with db.transaction() as s:
        system_state(s).mode = mode


def _mode(db: Database) -> Mode:
    with db.transaction() as s:
        return system_state(s).mode


def _position(db: Database, mode: Mode, status: PositionStatus, **values: Any) -> int:
    if status is PositionStatus.CLOSED:
        values.setdefault("closed_at", FakeClock().now())
    with db.transaction() as s:
        position = Position(
            mode=mode,
            venue="paper" if mode is Mode.PAPER else "binance",
            strategy="trend",
            symbol=factories.BTC,
            side=PositionSide.LONG,
            status=status,
            **values,
        )
        s.add(position)
        s.flush()
        return position.id


def _order(db: Database, mode: Mode, position_id: int, status: OrderStatus) -> None:
    with db.transaction() as s:
        s.add(
            Order(
                mode=mode,
                venue="paper" if mode is Mode.PAPER else "binance",
                symbol=factories.BTC,
                client_order_id=client_order_id(mode, OrderRole.STOP_LOSS),
                position_id=position_id,
                role=OrderRole.STOP_LOSS,
                side=OrderSide.SELL,
                order_type=OrderType.STOP_LOSS,
                quantity=D("0.01"),
                stop_price=D("88200"),
                status=status,
            )
        )


# ---------------------------------------------------------------------- mode


def test_the_mode_changes_when_nothing_is_open(db: Database) -> None:
    previous = admin.switch_mode(db, Mode.TESTNET, actor="cli", clock=FakeClock())

    assert (previous, _mode(db)) == (Mode.PAPER, Mode.TESTNET)
    with db.transaction() as s:
        assert system_state(s).updated_by == "cli"
        event = s.scalars(select(Event).where(Event.event_type == "mode_changed")).one()
        assert (event.actor, event.data) == ("cli", {"from": "paper", "to": "testnet"})


@pytest.mark.parametrize(
    "status",
    [
        PositionStatus.OPENING,
        PositionStatus.OPEN,
        PositionStatus.CLOSING,
        PositionStatus.NEEDS_ATTENTION,
    ],
)
def test_a_position_still_held_blocks_the_change(db: Database, status: PositionStatus) -> None:
    _position(db, Mode.PAPER, status)

    with pytest.raises(admin.Refused, match="1 posizioni"):
        admin.switch_mode(db, Mode.TESTNET, actor="cli", clock=FakeClock())
    assert _mode(db) is Mode.PAPER


@pytest.mark.parametrize(
    "status",
    [
        OrderStatus.INTENT,
        OrderStatus.SUBMITTING,
        OrderStatus.UNKNOWN,
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
    ],
)
def test_an_order_not_finished_blocks_the_change(db: Database, status: OrderStatus) -> None:
    _order(db, Mode.PAPER, _position(db, Mode.PAPER, PositionStatus.CLOSED), status)

    with pytest.raises(admin.Refused, match="1 ordini"):
        admin.switch_mode(db, Mode.TESTNET, actor="cli", clock=FakeClock())
    assert _mode(db) is Mode.PAPER


def test_what_is_finished_or_in_another_mode_does_not_block(db: Database) -> None:
    closed = _position(db, Mode.PAPER, PositionStatus.CLOSED)
    for status in (OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.NOT_FOUND):
        _order(db, Mode.PAPER, closed, status)
    _order(db, Mode.TESTNET, _position(db, Mode.TESTNET, PositionStatus.OPEN), OrderStatus.OPEN)

    admin.switch_mode(db, Mode.TESTNET, actor="cli", clock=FakeClock())

    assert _mode(db) is Mode.TESTNET  # the testnet engine reconciles what it finds there


def test_the_same_mode_changes_nothing(db: Database) -> None:
    assert admin.switch_mode(db, Mode.PAPER, actor="cli", clock=FakeClock()) is Mode.PAPER
    with db.transaction() as s:
        assert s.scalars(select(Event)).all() == []


def test_live_is_switched_to_like_the_others_once_checked_by_the_caller(db: Database) -> None:
    assert admin.switch_mode(db, Mode.LIVE, actor="cli", clock=FakeClock()) is Mode.PAPER

    assert _mode(db) is Mode.LIVE
    with db.transaction() as s:
        assert s.scalars(select(Event.data)).one() == {"from": "paper", "to": "live"}


# ---------------------------------------------------------------------- capital


def _move(db: Database, kind: CapitalEventKind, amount: str, free: str | None = None) -> Any:
    return admin.record_capital(
        db,
        mode=Mode.TESTNET,
        kind=kind,
        amount=D(amount),
        asset=USDC,
        free_balance=None if free is None else D(free),
        actor="cli",
        clock=FakeClock(),
        note="prova",
    )


def test_a_deposit_within_the_free_balance_becomes_the_bot_capital(db: Database) -> None:
    _set_mode(db, Mode.TESTNET)

    view = _move(db, CapitalEventKind.DEPOSIT, "1000", free="1500")

    assert (view.mode, view.allocated, view.cash) == (Mode.TESTNET, D("1000"), D("1000"))
    with db.transaction() as s:
        event = s.scalars(select(CapitalEvent)).one()
        assert (event.mode, event.kind, event.amount, event.asset, event.actor, event.note) == (
            Mode.TESTNET,
            CapitalEventKind.DEPOSIT,
            D("1000"),
            USDC,
            "cli",
            "prova",
        )
        audit = s.scalars(select(Event).where(Event.event_type == "capital_deposit")).one()
        assert audit.data == {"amount": "1000", "asset": USDC}


def test_the_bot_cash_never_exceeds_the_free_balance_of_the_account(db: Database) -> None:
    _set_mode(db, Mode.TESTNET)
    _move(db, CapitalEventKind.DEPOSIT, "1000", free="1500")

    with pytest.raises(admin.Refused, match="liberi"):
        _move(db, CapitalEventKind.DEPOSIT, "600", free="1500")  # 1000 + 600 > 1500

    _move(db, CapitalEventKind.DEPOSIT, "500", free="1500")
    assert admin.capital_view(db).allocated == D("1500")


def test_only_the_uninvested_cash_can_be_withdrawn(db: Database) -> None:
    _set_mode(db, Mode.TESTNET)
    _move(db, CapitalEventKind.DEPOSIT, "1000", free="1000")
    _position(db, Mode.TESTNET, PositionStatus.CLOSED, realized_pnl=D("50"))
    _position(db, Mode.TESTNET, PositionStatus.OPEN, quantity=D("0.01"), cost_basis_quote=D("600"))

    with pytest.raises(admin.Refused, match="non investiti"):
        _move(db, CapitalEventKind.WITHDRAWAL, "450.01")  # cash: 1000 + 50 - 600 = 450

    view = _move(db, CapitalEventKind.WITHDRAWAL, "450")
    assert (view.allocated, view.realized, view.cash) == (D("550"), D("50"), D("0"))
    with db.transaction() as s:
        amounts = s.scalars(select(CapitalEvent.amount).order_by(CapitalEvent.id)).all()
    assert amounts == [D("1000"), D("-450")]


def test_capital_is_not_moved_by_hand_in_paper(db: Database) -> None:
    with pytest.raises(admin.Refused, match="initial_balance"):
        admin.record_capital(
            db,
            mode=Mode.PAPER,
            kind=CapitalEventKind.DEPOSIT,
            amount=D("100"),
            asset=USDC,
            free_balance=D("1000"),
            actor="cli",
            clock=FakeClock(),
        )


def test_live_capital_is_its_own_and_bounded_by_the_live_account(db: Database) -> None:
    _set_mode(db, Mode.TESTNET)
    _move(db, CapitalEventKind.DEPOSIT, "5000", free="9000")
    _set_mode(db, Mode.LIVE)

    def deposit(amount: str, free: str) -> admin.CapitalView:
        return admin.record_capital(
            db,
            mode=Mode.LIVE,
            kind=CapitalEventKind.DEPOSIT,
            amount=D(amount),
            asset=USDC,
            free_balance=D(free),
            actor="cli",
            clock=FakeClock(),
        )

    assert admin.capital_view(db).allocated == 0  # the testnet's capital is not the live one
    with pytest.raises(admin.Refused, match="liberi"):
        deposit("1500", free="1000")
    assert deposit("1000", free="1000").allocated == D("1000")


def test_a_move_meant_for_another_mode_or_not_positive_is_refused(db: Database) -> None:
    with pytest.raises(admin.Refused, match="cambiata"):
        _move(db, CapitalEventKind.DEPOSIT, "100", free="1000")  # the database is in paper

    _set_mode(db, Mode.TESTNET)
    with pytest.raises(admin.Refused, match="maggiore di zero"):
        _move(db, CapitalEventKind.DEPOSIT, "0", free="1000")
    with db.transaction() as s:
        assert s.scalars(select(CapitalEvent)).all() == []


def test_book_cash_is_the_cash_of_the_valuation(world: World) -> None:
    world.open_position(quantity="0.01")
    world.prepare_entry(symbol=factories.ETH, quantity="0.1", limit="3000", stop="2900")

    with world.db.transaction() as s:
        valuation = value_portfolio(
            s,
            Mode.PAPER,
            world.market().quotes,
            fee_rate=D("0.001"),
            stop_slippage=D("0.005"),
            venue=world.desk.venue,
        )
        assert book_cash(s, Mode.PAPER, world.desk.venue) == valuation.cash
        assert valuation.cash < valuation.allocated_capital


# ---------------------------------------------------------------------- manual signal


def test_a_manual_signal_is_an_internal_signal_marked_as_from_the_cli(db: Database) -> None:
    _set_mode(db, Mode.TESTNET)

    stored = admin.inject_signal(
        db,
        strategy="manual",
        symbol=factories.BTC,
        action=Action.BUY,
        timeframe=Timeframe.H1,
        clock=FakeClock(),
        order_type=EntryOrderType.LIMIT,
        price=D("90000"),
        stop_loss=D("88200"),
        take_profit=D("95000"),
    )

    with db.transaction() as s:
        record = s.get_one(SignalRecord, stored.record_id)
        assert (record.mode, record.source, record.status) == (
            Mode.TESTNET,
            "internal",
            SignalStatus.RECEIVED,
        )
        assert record.external_id.startswith("cli-") and record.meta == {"origin": "cli"}
        assert (record.order_type, record.take_profit) == (EntryOrderType.LIMIT, D("95000"))
        assert record.raw_payload is not None and record.raw_payload["stop_loss"] == "88200"


def test_a_manual_signal_goes_through_validator_and_risk_manager(world: World) -> None:
    accepted = admin.inject_signal(
        world.db,
        strategy="trend",
        symbol=factories.BTC,
        action=Action.BUY,
        timeframe=Timeframe.H4,
        clock=world.clock,
        price=D("90000"),
        stop_loss=D("88200"),
    )
    rejected = admin.inject_signal(
        world.db,
        strategy="unknown",
        symbol=factories.ETH,
        action=Action.BUY,
        timeframe=Timeframe.H4,
        clock=world.clock,
        price=D("3000"),
        stop_loss=D("2900"),
    )

    world.pipeline.run(Gate(), world.settings.risk_limits)

    assert admin.signal_outcome(world.db, accepted.record_id)[0] is SignalStatus.PROCESSED
    status, reason = admin.signal_outcome(world.db, rejected.record_id)
    assert status is SignalStatus.REJECTED and reason
    with world.db.transaction() as s:
        position = s.scalars(select(Position)).one()
        assert (position.symbol, position.status) == (factories.BTC, PositionStatus.OPEN)


def test_an_invalid_manual_signal_is_refused_with_the_reason(db: Database) -> None:
    with pytest.raises(admin.Refused, match="stop_loss"):
        admin.inject_signal(
            db,
            strategy="manual",
            symbol=factories.BTC,
            action=Action.BUY,
            timeframe=Timeframe.H1,
            clock=FakeClock(),
            price=D("90000"),
        )
    with db.transaction() as s:
        assert s.scalars(select(SignalRecord)).all() == []


# ---------------------------------------------------------------------- status


def test_status_shows_blocks_processes_capital_and_positions(db: Database) -> None:
    clock = FakeClock()
    _set_mode(db, Mode.TESTNET)
    _move(db, CapitalEventKind.DEPOSIT, "1000", free="1000")
    position_id = _position(
        db,
        Mode.TESTNET,
        PositionStatus.OPEN,
        quantity=D("0.01"),
        cost_basis_quote=D("900"),
        avg_entry_price=D("90000"),
        stop_loss=D("88200"),
    )
    _order(db, Mode.TESTNET, position_id, OrderStatus.OPEN)
    _position(db, Mode.PAPER, PositionStatus.OPEN)  # another mode: not shown
    with db.transaction() as s:
        state = system_state(s)
        state.paused = True
        state.halted_until = clock.now() + timedelta(hours=3)
        state.halt_reason = "perdita 24h"
        s.add(
            Heartbeat(
                component="engine",
                status="running",
                started_at=clock.now(),
                last_beat_at=clock.now(),
            )
        )

    info = admin.status(db, clock)

    assert (info.mode, info.entries_allowed) == (Mode.TESTNET, False)
    assert info.blocks == ("pausa", "kill switch (perdita 24h)")
    assert [(p.component, p.status) for p in info.processes] == [("engine", "running")]
    assert (info.capital.allocated, info.capital.cash) == (D("1000"), D("100"))
    assert [(p.symbol, p.status, p.stop_loss) for p in info.positions] == [
        (factories.BTC, "open", D("88200"))
    ]
    assert info.open_orders == 1 and info.equity is None
