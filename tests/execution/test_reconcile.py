"""Reconciliation against the simulated exchange: crashes in the middle of a flow, orders
the books do not know, excess protection, missing coins, positions without a decision.

Every scenario runs on SQLite and, when configured, on PostgreSQL.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from ksb.core.enums import (
    CloseReason,
    OrderRole,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionStatus,
    Priority,
)
from ksb.core.ids import client_order_id
from ksb.db.models import Order, Position
from ksb.execution.adapters.base import (
    ExchangeUnavailable,
    OrderRejected,
    OrderRequest,
    OrderSnapshot,
    RejectReason,
)
from ksb.execution.reconcile import Reconciler, ReconcileReport
from tests.support.factories import BTC
from tests.support.world import MODE, World

D = Decimal
RECEIVED = D("0.00999")  # 0.01 BTC bought, 0.1% commission paid in BTC


class Crash(Exception):
    """The engine process dies here."""


def _crash(*_args: Any, **_kwargs: Any) -> Any:
    raise Crash


def _reconcile(world: World, *, startup: bool = False) -> ReconcileReport:
    return Reconciler(world.engine).run(startup=startup)


def _live_stops(world: World, position_id: int) -> list[Order]:
    stops = world.orders(position_id, OrderRole.STOP_LOSS)
    return [o for o in stops if o.status is OrderStatus.OPEN]


def _crash_after_sending(world: World, position_id: int, *, reached_exchange: bool) -> None:
    """The engine marked the entry ``submitting`` and died before reading the answer."""
    [entry] = world.orders(position_id, OrderRole.ENTRY)
    with world.db.transaction() as s:
        order = s.get_one(Order, entry.id)
        order.status = OrderStatus.SUBMITTING
        order.attempts = 1
        order.submitted_at = world.clock.now()
    if reached_exchange:
        world.exchange.place_order(
            OrderRequest(
                client_order_id=entry.client_order_id,
                symbol=entry.symbol,
                side=entry.side,
                order_type=entry.order_type,
                quantity=entry.quantity,
                price=entry.price,
                time_in_force=entry.time_in_force,
            )
        )


def _bot_stop(quantity: Decimal) -> OrderRequest:
    return OrderRequest(
        client_order_id=client_order_id(MODE, OrderRole.STOP_LOSS),
        symbol=BTC,
        side=OrderSide.SELL,
        order_type=OrderType.STOP_LOSS,
        quantity=quantity,
        stop_price=D("88200"),
    )


def _given_up_as_not_found(world: World, position_id: int, request: OrderRequest) -> None:
    """Book ``request`` as a stop of the position that the lookups never found."""
    with world.db.transaction() as s:
        order = world.desk.create(
            s,
            s.get_one(Position, position_id),
            role=OrderRole.STOP_LOSS,
            side=request.side,
            order_type=request.order_type,
            quantity=request.quantity,
            client_order_id=request.client_order_id,
            stop_price=request.stop_price,
        )
        order.status = OrderStatus.NOT_FOUND
        order.submitted_at = world.clock.now()


# ---------------------------------------------------------------------- nothing to do


def test_books_in_order_are_left_alone(world: World) -> None:
    position_id = world.open_position()
    calls = len(world.exchange.calls)

    report = _reconcile(world, startup=True)

    assert report == ReconcileReport()
    sent = {"place", "oco", "cancel", "cancel_list"}
    assert not sent & set(world.exchange.calls[calls:])
    assert world.engine.is_protected(position_id)


def test_the_users_own_orders_are_never_touched(world: World) -> None:
    world.exchange.set_balance("BTC", D("0.5"))
    world.exchange.place_foreign_order(
        OrderRequest(
            client_order_id="web_7f3a9c",
            symbol=BTC,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_LOSS,
            quantity=D("0.5"),
            stop_price=D("80000"),
        )
    )
    world.open_position()

    report = _reconcile(world)

    assert world.exchange.order("web_7f3a9c").status is OrderStatus.OPEN
    assert report == ReconcileReport()


# ---------------------------------------------------------------------- crashes


def test_entry_saved_but_never_sent_is_dropped_not_sent_late(world: World) -> None:
    position_id = world.prepare_entry()  # the engine died before sending it

    report = _reconcile(world, startup=True)

    assert world.exchange.count("place") == 0
    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert entry.status is OrderStatus.CANCELED
    position = world.position(position_id)
    assert (position.status, position.close_reason) == (
        PositionStatus.CLOSED,
        CloseReason.NOT_FILLED,
    )
    assert report.complete and not report.blocked_symbols


def test_entry_sent_before_a_crash_is_found_and_protected(world: World) -> None:
    position_id = world.prepare_entry()
    _crash_after_sending(world, position_id, reached_exchange=True)
    world.clock.advance(120)  # restart

    report = _reconcile(world, startup=True)

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert (entry.status, entry.attempts) == (OrderStatus.FILLED, 1)
    assert world.exchange.count("place") == 1  # never sent again
    assert world.position(position_id).status is PositionStatus.OPEN
    assert world.engine.is_protected(position_id)
    assert report.complete and not report.blocked_symbols


def test_entry_lost_before_the_exchange_is_not_resent(world: World) -> None:
    position_id = world.prepare_entry()
    _crash_after_sending(world, position_id, reached_exchange=False)
    world.clock.advance(120)

    report = _reconcile(world, startup=True)

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert entry.status is OrderStatus.NOT_FOUND
    assert world.position(position_id).status is PositionStatus.OPENING  # watched for a while
    assert report.complete

    world.clock.advance(timedelta(minutes=15).total_seconds())
    _reconcile(world)

    assert world.position(position_id).status is PositionStatus.CLOSED
    assert world.exchange.count("place") == 0


def test_lookups_failing_at_startup_keep_the_run_incomplete(world: World) -> None:
    position_id = world.prepare_entry()
    _crash_after_sending(world, position_id, reached_exchange=True)
    world.clock.advance(120)
    world.exchange.fail_next("fetch", ExchangeUnavailable("502 Bad Gateway"), times=5)

    report = _reconcile(world, startup=True)

    assert not report.complete
    assert report.blocked_symbols == {BTC}
    assert world.position(position_id).status is PositionStatus.OPENING
    assert any("sconosciuto" in body for body in world.notifications(Priority.WARNING))

    world.exchange.clear_faults()
    report = _reconcile(world, startup=True)

    assert report.complete and not report.blocked_symbols
    assert world.position(position_id).status is PositionStatus.OPEN
    assert world.engine.is_protected(position_id)


def test_stop_saved_but_never_sent_is_replaced_at_restart(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    position_id = world.prepare_entry()
    monkeypatch.setattr(world.desk, "send_oco", _crash)
    with pytest.raises(Crash):
        world.engine.execute_entry(position_id)
    monkeypatch.undo()
    [stale] = world.orders(position_id, OrderRole.STOP_LOSS)
    assert stale.status is OrderStatus.INTENT

    report = _reconcile(world, startup=True)

    stale, current = world.orders(position_id, OrderRole.STOP_LOSS)
    assert (stale.status, current.status) == (OrderStatus.CANCELED, OrderStatus.OPEN)
    assert world.engine.is_protected(position_id)
    assert world.exchange.count("oco") == 1
    assert report.complete and not report.blocked_symbols


def test_close_interrupted_by_a_crash_is_completed_at_restart(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    position_id = world.open_position()
    monkeypatch.setattr(world.desk, "send", _crash)
    with pytest.raises(Crash):
        world.engine.close_position(position_id, CloseReason.MANUAL)
    monkeypatch.undo()
    [unsent] = world.orders(position_id, OrderRole.EXIT)
    assert unsent.status is OrderStatus.INTENT
    assert world.position(position_id).status is PositionStatus.CLOSING

    report = _reconcile(world, startup=True)

    exits = world.orders(position_id, OrderRole.EXIT)
    assert [o.status for o in exits] == [OrderStatus.CANCELED, OrderStatus.FILLED]
    position = world.position(position_id)
    assert (position.status, position.close_reason) == (PositionStatus.CLOSED, CloseReason.MANUAL)
    assert position.quantity == 0
    assert report.complete and not report.blocked_symbols


# ---------------------------------------------------------------------- I4: orders on the exchange


def test_unknown_entry_on_the_exchange_is_cancelled(world: World) -> None:
    # The bot's entries are IOC and never rest on the book; what makes an order an
    # entry is its id, so a resting order carrying an entry id stands in for one.
    world.exchange.set_balance("BTC", D("0.01"))
    client = client_order_id(MODE, OrderRole.ENTRY)
    world.exchange.place_order(
        OrderRequest(
            client_order_id=client,
            symbol=BTC,
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT_MAKER,
            quantity=D("0.01"),
            price=D("95000"),
        )
    )

    report = _reconcile(world, startup=True)

    assert world.exchange.order(client).status is OrderStatus.CANCELED
    assert report.complete and not report.blocked_symbols
    [alert] = world.notifications(Priority.CRITICAL)
    assert "l'ho cancellato" in alert


def test_unknown_stop_is_left_in_place_and_blocks_its_symbol(world: World) -> None:
    world.exchange.set_balance("BTC", D("0.01"))
    stop = _bot_stop(D("0.01"))
    world.exchange.place_order(stop)

    first = _reconcile(world, startup=True)
    second = _reconcile(world)

    assert world.exchange.order(stop.client_order_id).status is OrderStatus.OPEN
    assert first.blocked_symbols == second.blocked_symbols == {BTC}
    assert first.complete  # the exchange answered: what is left is for the user
    [alert] = world.notifications(Priority.CRITICAL)  # once, not every minute
    assert "Lo lascio dov'è" in alert


def test_stop_given_up_as_not_found_shows_up_and_the_excess_is_replaced(world: World) -> None:
    position_id = world.open_position()
    # An older stop of the position, given up as not found, was placed after all. Next
    # to the current protection it would also sell the user's own coins.
    world.exchange.set_balance("BTC", RECEIVED)  # the user's coins, free
    late = _bot_stop(RECEIVED)
    world.exchange.place_order(late)
    _given_up_as_not_found(world, position_id, late)

    report = _reconcile(world)

    assert world.exchange.order(late.client_order_id).status is OrderStatus.CANCELED
    [stop] = _live_stops(world, position_id)
    assert stop.quantity == RECEIVED
    assert world.engine.is_protected(position_id)
    assert (world.exchange.locked["BTC"], world.exchange.free["BTC"]) == (RECEIVED, RECEIVED)
    assert any("adottato" in action for action in report.actions)
    assert report.complete and not report.blocked_symbols


def test_order_of_a_closed_position_still_open_is_cancelled(world: World) -> None:
    position_id = world.open_position()
    world.engine.close_position(position_id, CloseReason.MANUAL)
    world.exchange.set_balance("BTC", D("0.5"))  # the user's coins
    late = _bot_stop(RECEIVED)
    world.exchange.place_order(late)
    _given_up_as_not_found(world, position_id, late)

    report = _reconcile(world)

    assert world.exchange.order(late.client_order_id).status is OrderStatus.CANCELED
    assert world.exchange.free["BTC"] == D("0.5")
    [booked] = [o for o in world.orders(position_id) if o.client_order_id == late.client_order_id]
    assert booked.status is OrderStatus.CANCELED
    assert world.position(position_id).status is PositionStatus.CLOSED
    assert report.complete and not report.blocked_symbols
    assert any("era ancora aperto" in b for b in world.notifications(Priority.WARNING))


def test_protection_left_on_a_position_closed_in_the_books_is_cancelled(world: World) -> None:
    position_id = world.open_position()
    with world.db.transaction() as s:  # books closed while the OCO is still on the exchange
        position = s.get_one(Position, position_id)
        position.status = PositionStatus.CLOSED
        position.closed_at = world.clock.now()
        position.close_reason = CloseReason.MANUAL

    report = _reconcile(world)

    assert world.active_on_exchange() == []
    protective = world.orders(position_id, OrderRole.STOP_LOSS) + world.orders(
        position_id, OrderRole.TAKE_PROFIT
    )
    assert {o.status for o in protective} == {OrderStatus.CANCELED}
    assert report.complete and not report.blocked_symbols


# ---------------------------------------------------------------------- I3: balances


def test_coins_missing_from_the_account_freeze_the_position(world: World) -> None:
    position_id = world.open_position(take_profit=None)
    [stop] = _live_stops(world, position_id)
    # While the bot is down the user cancels the stop and sells the coins by hand; at
    # the restart the exchange turns new orders away for a while, so the engine cannot
    # find out by itself while placing the stop again.
    world.exchange.cancel_externally(stop.client_order_id)
    world.exchange.set_balance("BTC", D(0))
    world.exchange.fail_next(
        "place", OrderRejected("Too many requests.", reason=RejectReason.RATE_LIMIT, code=-1003)
    )

    report = _reconcile(world, startup=True)

    assert world.position(position_id).status is PositionStatus.NEEDS_ATTENTION
    assert BTC in report.blocked_symbols
    assert any("operazioni manuali" in b for b in world.notifications(Priority.CRITICAL))


def test_stop_executing_during_the_run_is_not_taken_for_missing_coins(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    position_id = world.open_position(take_profit=None)
    fetch_open_orders = world.exchange.fetch_open_orders

    def market_drops_meanwhile(symbol: str | None = None) -> list[OrderSnapshot]:
        orders = fetch_open_orders(symbol)
        if symbol is None:
            world.exchange.set_quote(BTC, D("88000"))  # the stop executes right now
        return orders

    monkeypatch.setattr(world.exchange, "fetch_open_orders", market_drops_meanwhile)
    report = _reconcile(world)
    monkeypatch.undo()

    assert world.position(position_id).status is PositionStatus.OPEN  # not frozen
    assert report == ReconcileReport()

    world.tick()

    position = world.position(position_id)
    assert (position.status, position.close_reason) == (
        PositionStatus.CLOSED,
        CloseReason.STOP_LOSS,
    )


# ---------------------------------------------------------------------- I5 and exchange errors


def test_position_without_a_risk_decision_blocks_its_symbol(world: World) -> None:
    position_id = world.open_position()
    with world.db.transaction() as s:
        s.get_one(Position, position_id).risk_decision_id = None

    first = _reconcile(world)
    second = _reconcile(world)

    assert first.blocked_symbols == second.blocked_symbols == {BTC}
    [alert] = world.notifications(Priority.CRITICAL)  # once, not every minute
    assert "Risk Manager" in alert


def test_exchange_down_at_startup_leaves_the_run_incomplete(world: World) -> None:
    world.open_position()
    world.exchange.fail_next("balances", ExchangeUnavailable("timeout"))
    world.exchange.fail_next("open_orders", ExchangeUnavailable("timeout"), times=5)

    report = _reconcile(world, startup=True)

    assert not report.complete
    assert any("saldi" in problem for problem in report.problems)
    assert any("ordini aperti" in problem for problem in report.problems)
