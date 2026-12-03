"""Execution Engine against the simulated exchange: fills, faults, lost responses, exits.

Every scenario runs on SQLite and, when configured, on PostgreSQL.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from ksb.core.enums import (
    CloseReason,
    OrderRole,
    OrderStatus,
    OrderType,
    PositionStatus,
    Priority,
)
from ksb.core.numbers import derived
from ksb.db.models import Order
from ksb.db.session import system_state
from ksb.execution.adapters.base import (
    ExchangeUnavailable,
    OrderOutcomeUnknown,
    OrderRejected,
    RejectReason,
)
from ksb.execution.engine import CloseOutcome, ProtectOutcome
from tests.support.factories import BTC, rules
from tests.support.world import World

D = Decimal
RECEIVED = D("0.00999")  # 0.01 BTC bought, 0.1% commission paid in BTC


def _stop(world: World, position_id: int, status: OrderStatus = OrderStatus.OPEN) -> list[Order]:
    return [o for o in world.orders(position_id, OrderRole.STOP_LOSS) if o.status is status]


# ---------------------------------------------------------------------- entries


def test_entry_is_filled_and_protected_by_an_oco(world: World) -> None:
    position_id = world.open_position()

    position = world.position(position_id)
    assert position.status is PositionStatus.OPEN
    assert position.quantity == RECEIVED
    assert position.cost_basis_quote == D("900")
    [stop] = _stop(world, position_id)
    [target] = world.orders(position_id, OrderRole.TAKE_PROFIT)
    assert stop.order_type is OrderType.STOP_LOSS
    assert (stop.quantity, stop.stop_price) == (RECEIVED, D("88200"))
    assert (target.status, target.price) == (OrderStatus.OPEN, D("93600"))
    assert stop.list_client_order_id == target.list_client_order_id is not None
    assert world.exchange.locked["BTC"] == RECEIVED
    assert world.engine.is_protected(position_id)
    assert any("Ingresso BTC/USDC (trend)" in body for body in world.notifications())


def test_without_a_target_the_protection_is_a_plain_stop(world: World) -> None:
    position_id = world.open_position(take_profit=None)

    assert world.exchange.count("oco") == 0
    assert len(_stop(world, position_id)) == 1
    assert world.engine.is_protected(position_id)


def test_stop_limit_is_used_where_stop_market_is_not_allowed(world: World) -> None:
    only_limit = rules(order_types=frozenset({"LIMIT", "LIMIT_MAKER", "MARKET", "STOP_LOSS_LIMIT"}))
    world.exchange.rules[BTC] = only_limit
    world.rules._rules[BTC] = only_limit

    position_id = world.open_position(take_profit=None)

    [stop] = _stop(world, position_id)
    assert stop.order_type is OrderType.STOP_LOSS_LIMIT
    assert (stop.stop_price, stop.price) == (D("88200"), D("87318"))  # 1% below the trigger


def test_partial_entry_protects_only_what_was_bought(world: World) -> None:
    world.exchange.taker_liquidity[BTC] = D("0.004")

    position_id = world.open_position()

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert (entry.status, entry.filled_quantity) == (OrderStatus.EXPIRED, D("0.004"))
    assert world.position(position_id).quantity == D("0.003996")
    [stop] = _stop(world, position_id)
    assert stop.quantity == D("0.00399")  # rounded down to the lot step
    assert world.engine.is_protected(position_id)


def test_entry_not_filled_closes_the_position(world: World) -> None:
    position_id = world.open_position(limit="89000")  # below the ask: the IOC expires

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.NOT_FILLED
    assert world.orders(position_id, OrderRole.STOP_LOSS) == []
    assert any("non eseguito" in body for body in world.notifications())


def test_rejected_entry_closes_the_position_and_says_why(world: World) -> None:
    world.exchange.set_balance("USDC", D("100"))

    position_id = world.open_position()

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert entry.status is OrderStatus.REJECTED
    assert world.position(position_id).close_reason is CloseReason.NOT_FILLED
    assert any("saldo insufficiente" in b for b in world.notifications(Priority.WARNING))


def test_entry_is_not_sent_while_entries_are_blocked(world: World) -> None:
    with world.db.transaction() as s:
        system_state(s).halted_until = world.clock.now() + timedelta(hours=24)
    position_id = world.prepare_entry()

    world.engine.execute_entry(position_id)

    assert world.exchange.count("place") == 0
    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert entry.status is OrderStatus.CANCELED
    assert world.position(position_id).status is PositionStatus.CLOSED


# ---------------------------------------------------------------------- lost responses


def test_lost_entry_response_is_resolved_by_lookup_without_resending(world: World) -> None:
    world.exchange.fail_next("place", OrderOutcomeUnknown("timeout"), after=True)

    position_id = world.open_position(take_profit=None)

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert (entry.status, entry.attempts) == (OrderStatus.FILLED, 1)
    assert world.position(position_id).status is PositionStatus.OPEN
    assert world.exchange.count("place") == 2  # the entry once, then the stop
    assert world.engine.is_protected(position_id)


def test_entry_absent_after_the_grace_period_is_never_resent(world: World) -> None:
    world.exchange.fail_next("place", OrderOutcomeUnknown("timeout"))  # never reached Binance

    position_id = world.open_position()

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert entry.status is OrderStatus.NOT_FOUND
    assert world.clock.sleeps == [0.5, 1, 2, 4, 8, 8, 6.5]  # backoff up to the 30 s deadline
    # The slot stays reserved while a late appearance is still possible.
    assert world.position(position_id).status is PositionStatus.OPENING
    world.tick(60)
    assert world.position(position_id).status is PositionStatus.OPENING

    world.tick(15 * 60)

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.NOT_FILLED
    assert world.exchange.count("place") == 1
    assert any("non viene reinviato" in b for b in world.notifications(Priority.WARNING))


def test_failed_lookups_leave_the_entry_unknown_until_the_exchange_answers(world: World) -> None:
    world.exchange.fail_next("place", OrderOutcomeUnknown("timeout"), after=True)
    world.exchange.fail_next("fetch", ExchangeUnavailable("down"), times=1000)

    position_id = world.open_position(take_profit=None)

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert entry.status is OrderStatus.UNKNOWN
    assert world.position(position_id).status is PositionStatus.OPENING
    assert any("sconosciuto" in b for b in world.notifications(Priority.WARNING))

    world.exchange.clear_faults()
    world.tick()

    assert world.position(position_id).status is PositionStatus.OPEN
    assert world.engine.is_protected(position_id)
    assert world.exchange.count("place") == 2


def test_entry_that_shows_up_late_is_adopted_and_protected(world: World) -> None:
    world.exchange.hide_next_order(lookups=8)  # every lookup of the grace period misses it
    world.exchange.fail_next("place", OrderOutcomeUnknown("timeout"), after=True)

    position_id = world.open_position(take_profit=None)
    assert world.orders(position_id, OrderRole.ENTRY)[0].status is OrderStatus.NOT_FOUND

    world.tick()

    [entry] = world.orders(position_id, OrderRole.ENTRY)
    assert entry.status is OrderStatus.FILLED
    assert world.position(position_id).status is PositionStatus.OPEN
    assert world.engine.is_protected(position_id)
    assert world.exchange.count("place") == 2  # entry once, then the stop
    assert any("in ritardo" in body for body in world.notifications())


# ---------------------------------------------------------------------- protection failures


def test_stop_that_would_trigger_immediately_exits_at_market(world: World) -> None:
    world.exchange.set_quote(BTC, D("88100"), D("90000"))  # bid already below the stop

    position_id = world.open_position()

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.STOP_LOSS
    # 0.00999 sold at 88100 = 880.119, minus 0.1% commission, against 900 paid.
    assert position.realized_pnl == D("-20.761119")
    assert any("prezzo già sotto lo stop" in b for b in world.notifications(Priority.CRITICAL))


def test_target_already_reached_exits_as_take_profit(world: World) -> None:
    position_id = world.open_position(take_profit="89990")  # bid is 89990

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.TAKE_PROFIT


def test_lost_oco_response_is_resolved_without_a_duplicate(world: World) -> None:
    world.exchange.fail_next("oco", OrderOutcomeUnknown("timeout"), after=True)

    position_id = world.open_position()

    assert world.exchange.count("oco") == 1
    assert world.engine.is_protected(position_id)
    assert len(world.active_on_exchange()) == 2


def test_oco_absent_after_the_grace_period_is_placed_again_with_new_ids(world: World) -> None:
    world.exchange.fail_next("oco", OrderOutcomeUnknown("timeout"))

    position_id = world.open_position()

    statuses = [o.status for o in world.orders(position_id, OrderRole.STOP_LOSS)]
    assert statuses == [OrderStatus.NOT_FOUND, OrderStatus.OPEN]
    assert world.exchange.count("oco") == 2
    assert len(world.active_on_exchange()) == 2
    assert world.engine.is_protected(position_id)


def test_stop_rejected_by_a_filter_exits_at_market(world: World) -> None:
    error = OrderRejected("Filter failure: PRICE_FILTER", reason=RejectReason.FILTER, code=-1013)
    world.exchange.fail_next("oco", error)

    position_id = world.open_position()

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.PROTECTION_FAILED
    assert world.active_on_exchange() == []
    assert any("stop non piazzato" in b for b in world.notifications(Priority.CRITICAL))


def test_rate_limited_stop_is_retried_after_the_cooldown(world: World) -> None:
    error = OrderRejected("Too many requests", reason=RejectReason.RATE_LIMIT, retry_after=30)
    world.exchange.fail_next("oco", error)

    position_id = world.open_position()

    assert world.position(position_id).status is PositionStatus.OPEN
    assert not world.engine.is_protected(position_id)
    assert any("SENZA stop" in b for b in world.notifications(Priority.CRITICAL))
    world.tick(15)  # still in the cooldown: nothing is sent
    assert world.exchange.count("oco") == 1

    world.tick(30)

    assert world.engine.is_protected(position_id)
    assert world.exchange.count("oco") == 2


def test_stop_quantity_is_capped_to_the_free_balance_within_rounding(world: World) -> None:
    world.exchange.set_balance("BTC", D("-0.00003"))  # 0.00003 BTC fewer than the bot bought

    position_id = world.open_position()

    [stop] = _stop(world, position_id)
    assert stop.quantity == D("0.00996")
    assert world.position(position_id).status is PositionStatus.OPEN


def test_coins_sold_outside_the_bot_freeze_the_position(world: World) -> None:
    position_id = world.open_position()
    world.exchange.cancel_externally(_stop(world, position_id)[0].client_order_id)
    world.exchange.set_balance("BTC", D("0"))  # sold by hand

    world.tick()

    assert world.position(position_id).status is PositionStatus.NEEDS_ATTENTION
    assert any("intervento" in b for b in world.notifications(Priority.CRITICAL))
    assert world.engine.close_position(position_id, CloseReason.SIGNAL) is (
        CloseOutcome.NEEDS_ATTENTION
    )


def test_nothing_loops_when_every_order_is_rejected(world: World) -> None:
    position_id = world.open_position(take_profit=None)
    world.exchange.rules[BTC] = replace(world.exchange.rules[BTC], trading=False)  # halted
    world.exchange.cancel_externally(_stop(world, position_id)[0].client_order_id)
    places_before = world.exchange.count("place")

    world.tick()

    assert world.exchange.count("place") - places_before <= 4
    assert world.position(position_id).status is PositionStatus.OPEN
    assert not world.engine.is_protected(position_id)
    alerts = world.notifications(Priority.CRITICAL)
    assert any("chiusura non riuscita" in b and "SENZA stop" in b for b in alerts)


# ---------------------------------------------------------------------- monitoring


def test_executed_stop_closes_the_position_with_exact_pnl(world: World) -> None:
    position_id = world.open_position()

    world.exchange.set_quote(BTC, D("88100"), D("88110"))  # the stop fires on the exchange
    world.tick()

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.STOP_LOSS
    assert position.realized_pnl == D("-20.761119")
    assert (position.quantity, position.dust_quantity) == (D("0"), D("0"))
    assert world.active_on_exchange() == []  # the take-profit leg expired with the list
    assert any("stop loss" in body for body in world.notifications(Priority.INFO))


def test_partial_take_profit_reprotects_the_rest(world: World) -> None:
    position_id = world.open_position()
    world.exchange.maker_liquidity[BTC] = D("0.004")
    world.exchange.set_quote(BTC, D("93600"), D("93610"))  # target touched: 0.004 sold
    world.exchange.set_quote(BTC, D("93000"), D("93010"))  # and the price falls back

    world.tick()

    position = world.position(position_id)
    assert position.status is PositionStatus.OPEN
    assert position.quantity == D("0.00599")
    sold_cost = derived(D("900") * D("0.004") / RECEIVED)
    assert position.realized_pnl == D("374.0256") - sold_cost  # 374.4 minus 0.1%
    [stop] = _stop(world, position_id)
    assert stop.quantity == D("0.00599")
    assert world.engine.is_protected(position_id)

    world.exchange.set_quote(BTC, D("88100"), D("88110"))
    world.tick()

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.STOP_LOSS
    assert position.cost_basis_quote == 0


def test_stop_cancelled_by_hand_is_replaced(world: World) -> None:
    position_id = world.open_position()
    world.exchange.cancel_externally(_stop(world, position_id)[0].client_order_id)

    world.tick()

    assert world.engine.is_protected(position_id)
    assert len(world.active_on_exchange()) == 2


def test_books_stay_open_until_every_execution_is_imported(world: World) -> None:
    world.exchange.delay_trades_of_next_order(0)  # entry
    world.exchange.delay_trades_of_next_order(0)  # take-profit leg
    world.exchange.delay_trades_of_next_order(2)  # stop leg: trades reported late
    position_id = world.open_position()
    world.exchange.set_quote(BTC, D("88100"), D("88110"))

    world.tick()
    world.tick()

    assert world.position(position_id).status is PositionStatus.OPEN
    assert world.exchange.count("place") == 1  # no sale on top of the executed stop

    world.tick()

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.realized_pnl == D("-20.761119")


def test_trailing_stop_follows_the_price_up_and_never_down(world: World) -> None:
    position_id = world.open_position(take_profit=None, trailing="2")

    world.exchange.set_quote(BTC, D("92000"), D("92010"))
    world.tick()
    assert world.position(position_id).stop_loss == D("90160")  # 2% below 92000
    [stop] = _stop(world, position_id)
    assert stop.stop_price == D("90160")

    world.exchange.set_quote(BTC, D("91000"), D("91010"))
    world.tick()
    world.exchange.set_quote(BTC, D("92100"), D("92110"))  # below the minimum move
    world.tick()
    assert world.position(position_id).stop_loss == D("90160")
    assert world.engine.move_stop(position_id, D("88000")) is ProtectOutcome.PROTECTED
    assert world.position(position_id).stop_loss == D("90160")

    world.exchange.set_quote(BTC, D("90100"), D("90110"))
    world.tick()

    position = world.position(position_id)
    assert position.status is PositionStatus.CLOSED
    assert position.close_reason is CloseReason.TRAILING_STOP
    # Sold at 90100 after a gap below the stop: 900.099 minus 0.1%, against 900 paid
    # (the entry commission, paid in BTC, is part of the cost).
    assert position.realized_pnl == D("-0.801099")


# ---------------------------------------------------------------------- exits


def test_close_cancels_the_protection_and_sells_at_market(world: World) -> None:
    position_id = world.open_position()

    outcome = world.engine.close_position(position_id, CloseReason.SIGNAL)

    assert outcome is CloseOutcome.CLOSED
    position = world.position(position_id)
    assert position.close_reason is CloseReason.SIGNAL
    # 0.00999 sold at the bid (89990) = 899.0001, minus 0.1%, against 900 paid.
    assert position.realized_pnl == D("-1.8989001")
    assert world.active_on_exchange() == []
    assert world.exchange.locked["BTC"] == 0


def test_close_after_the_stop_fired_does_not_sell_twice(world: World) -> None:
    position_id = world.open_position()
    world.exchange.set_quote(BTC, D("88100"), D("88110"))  # fired, the bot has not polled yet

    outcome = world.engine.close_position(position_id, CloseReason.SIGNAL)

    assert outcome is CloseOutcome.CLOSED
    assert world.position(position_id).close_reason is CloseReason.STOP_LOSS
    assert world.exchange.count("place") == 1  # only the entry: no market sale


def test_lost_sale_response_is_resolved_without_selling_twice(world: World) -> None:
    position_id = world.open_position()
    world.exchange.fail_next("place", OrderOutcomeUnknown("timeout"), after=True)

    outcome = world.engine.close_position(position_id, CloseReason.SIGNAL)

    assert outcome is CloseOutcome.CLOSED
    assert world.exchange.count("place") == 2  # entry + one sale


def test_sale_with_unknown_outcome_is_not_repeated_until_resolved(world: World) -> None:
    position_id = world.open_position()
    world.exchange.fail_next("place", OrderOutcomeUnknown("timeout"))  # the sale never arrived
    world.exchange.fail_next("fetch", ExchangeUnavailable("down"), times=1000)

    outcome = world.engine.close_position(position_id, CloseReason.SIGNAL)

    assert outcome is CloseOutcome.UNKNOWN
    assert world.position(position_id).status is PositionStatus.CLOSING
    assert any("vendita con esito sconosciuto" in b for b in world.notifications(Priority.CRITICAL))
    world.tick()
    assert world.exchange.count("place") == 2  # still only the first attempt

    world.exchange.clear_faults()
    world.tick()

    assert world.position(position_id).status is PositionStatus.CLOSED
    assert world.exchange.count("place") == 3  # a new sale, only once the first was ruled out
    exits = world.orders(position_id, OrderRole.EXIT)
    assert [o.status for o in exits] == [OrderStatus.NOT_FOUND, OrderStatus.FILLED]


def test_rejected_sale_puts_the_stop_back(world: World) -> None:
    position_id = world.open_position()
    error = OrderRejected("Market is closed.", reason=RejectReason.OTHER, code=-1013)
    world.exchange.fail_next("place", error)

    outcome = world.engine.close_position(position_id, CloseReason.SIGNAL)

    assert outcome is CloseOutcome.FAILED
    assert world.position(position_id).status is PositionStatus.OPEN
    assert world.engine.is_protected(position_id)
    assert any("Stop ripristinato" in b for b in world.notifications(Priority.CRITICAL))


def test_close_is_abandoned_if_the_stop_cannot_be_cancelled(world: World) -> None:
    position_id = world.open_position()
    world.exchange.fail_next("cancel_list", ExchangeUnavailable("down"))
    world.exchange.fail_next("fetch", ExchangeUnavailable("down"), times=2)

    outcome = world.engine.close_position(position_id, CloseReason.SIGNAL)

    assert outcome is CloseOutcome.FAILED
    assert world.position(position_id).status is PositionStatus.OPEN
    assert len(world.active_on_exchange()) == 2
    assert world.exchange.count("place") == 1


def test_poll_with_nothing_to_do_sends_nothing(world: World) -> None:
    world.open_position()
    writes = ("place", "oco", "cancel", "cancel_list")
    before = {op: world.exchange.count(op) for op in writes}

    world.tick()
    world.tick()

    assert {op: world.exchange.count(op) for op in writes} == before
