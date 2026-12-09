"""Risk Manager: each check of §5.3, the sizing on real portfolio state, closes.

The world holds 10 000 USDC of allocated capital; BTC is quoted 89 990 / 90 000.
Entries are sized on the IOC limit 90 450 (ask + 0.5%) and the stop 88 200: a
unit loss of 2 869.65 with fees and a slipped stop (see tests/unit/test_sizing.py).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from ksb.config.settings import RiskLimits
from ksb.core.enums import (
    OrderRole,
    OrderStatus,
    OrderType,
    PositionStatus,
    TimeInForce,
)
from ksb.db.models import EquitySnapshot, Order, Position, RiskDecision, SignalRecord
from ksb.db.session import system_state
from ksb.risk.manager import Decision, DecisionKind, Gate, MarketView
from tests.support.factories import BTC, ETH, rules
from tests.support.world import MODE, World

D = Decimal


def _limits(world: World, **changes: Any) -> RiskLimits:
    return world.settings.risk_limits.model_copy(update=changes)


def _decide(
    world: World,
    record_id: int,
    *,
    gate: Gate | None = None,
    market: MarketView | None = None,
    limits: RiskLimits | None = None,
) -> Decision:
    with world.db.transaction() as s:
        return world.risk.decide(
            s,
            s.get_one(SignalRecord, record_id),
            market=market or world.market(),
            gate=gate or Gate(),
            limits=limits or world.settings.risk_limits,
        )


def _row(world: World, decision: Decision) -> RiskDecision:
    with world.db.transaction() as s:
        return s.get_one(RiskDecision, decision.decision_id)


def _snapshot(world: World, equity: str, hours_ago: float) -> None:
    with world.db.transaction() as s:
        s.add(
            EquitySnapshot(
                mode=MODE,
                ts=world.clock.now() - timedelta(hours=hours_ago),
                source="engine",
                equity=D(equity),
                cash=D(equity),
                positions_value=D(0),
                unrealized_pnl=D(0),
                realized_pnl_total=D(0),
                high_water_mark=D(equity),
                drawdown_pct=D(0),
            )
        )


def _binding(row: RiskDecision) -> str:
    [check] = [c for c in row.checks if c["check"] == "risk_budget"]
    return str(check["detail"])


# ---------------------------------------------------------------------- approved entries


def test_entry_is_sized_on_the_limit_price_and_saved_with_its_position(world: World) -> None:
    record_id = world.store_signal(take_profit="93600")

    decision = _decide(world, record_id)

    assert decision.approved and decision.kind is DecisionKind.ENTRY
    row = _row(world, decision)
    assert (row.quantity, row.entry_price, row.stop_loss) == (D("0.03316"), D("90450"), D("88200"))
    assert (row.notional, row.risk_amount, row.risk_pct) == (
        D("2999.322"),
        D("95.157594"),
        D("0.95157594"),
    )
    assert row.equity == D("10000") and row.inputs["limited_by"] == "notional"
    assert all(check["passed"] for check in row.checks)
    with world.db.transaction() as s:
        position = s.get_one(Position, decision.position_id)
        [entry] = s.query(Order).filter(Order.position_id == position.id).all()
    assert position.status is PositionStatus.OPENING
    assert (position.risk_decision_id, position.open_signal_id) == (row.id, record_id)
    assert (position.stop_loss, position.take_profit) == (D("88200"), D("93600"))
    assert (entry.role, entry.status, entry.order_type, entry.time_in_force) == (
        OrderRole.ENTRY,
        OrderStatus.INTENT,
        OrderType.LIMIT,
        TimeInForce.IOC,
    )
    assert (entry.quantity, entry.price) == (D("0.03316"), D("90450"))


def test_a_limit_signal_never_pays_more_than_its_price(world: World) -> None:
    record_id = world.store_signal(order_type="limit", price="90100")

    row = _row(world, _decide(world, record_id))

    # unit loss 1900 + 90.10 + 529.20; the notional cap still binds: 3000 / 90100
    assert (row.entry_price, row.quantity) == (D("90100"), D("0.03329"))


def test_a_stop_limit_symbol_is_sized_for_the_wider_exit(world: World) -> None:
    only_limit = frozenset({"LIMIT", "LIMIT_MAKER", "MARKET", "STOP_LOSS_LIMIT"})
    world.rules._rules[BTC] = rules(BTC, order_types=only_limit)

    row = _row(world, _decide(world, world.store_signal()))

    # The exit can be 1% below the stop instead of 0.5%: 2250 + 90.45 + 88200 x 1.1%
    assert D(row.inputs["unit_loss"]) == D("3310.65")
    assert (row.quantity, row.inputs["limited_by"]) == (D("0.0302"), "risk")


# ---------------------------------------------------------------------- refusals


def _pause(world: World) -> None:
    with world.db.transaction() as s:
        system_state(s).paused = True


def _lock(world: World) -> None:
    with world.db.transaction() as s:
        system_state(s).locked = True


def _halt(world: World) -> None:
    with world.db.transaction() as s:
        system_state(s).halted_until = world.clock.now() + timedelta(hours=24)


@pytest.mark.parametrize(
    ("setup", "gate", "code"),
    [
        (_pause, Gate(), "paused"),
        (_lock, Gate(), "drawdown_lock"),
        (_halt, Gate(), "kill_switch"),
        (None, Gate(reconciled=False), "reconciling"),
        (None, Gate(exchange_ok=False), "exchange_errors"),
    ],
)
def test_no_entries_while_the_system_blocks_them(
    world: World, setup: Callable[[World], None] | None, gate: Gate, code: str
) -> None:
    if setup is not None:
        setup(world)

    decision = _decide(world, world.store_signal(), gate=gate)

    assert (decision.approved, decision.code) == (False, code)
    assert _row(world, decision).approved is False  # refusals are saved too
    with world.db.transaction() as s:
        assert s.query(Position).count() == 0


def test_short_signals_are_refused_on_spot(world: World) -> None:
    decision = _decide(world, world.store_signal(action="sell", stop_loss="91800"))

    assert decision.code == "long_only"


def test_one_position_per_strategy_and_symbol(world: World) -> None:
    world.open_position()

    assert _decide(world, world.store_signal()).code == "position_exists"


def _unresolved_order(world: World) -> None:
    position_id = world.prepare_entry(strategy="other")
    with world.db.transaction() as s:
        s.query(Order).filter(Order.position_id == position_id).one().status = OrderStatus.UNKNOWN


def _frozen_position(world: World) -> None:
    position_id = world.open_position(strategy="other")
    world.engine.mark_needs_attention(position_id, "test")


@pytest.mark.parametrize(
    ("setup", "gate"),
    [
        (None, Gate(blocked_symbols=frozenset({BTC}))),
        (_unresolved_order, Gate()),
        (_frozen_position, Gate()),
    ],
)
def test_a_symbol_with_something_unclear_is_blocked_for_every_strategy(
    world: World, setup: Callable[[World], None] | None, gate: Gate
) -> None:
    if setup is not None:
        setup(world)

    assert _decide(world, world.store_signal(), gate=gate).code == "symbol_blocked"


def test_number_of_open_positions_is_capped(world: World) -> None:
    world.open_position(symbol=ETH, quantity="0.5", limit="3015", stop="2850", take_profit=None)

    decision = _decide(world, world.store_signal(), limits=_limits(world, max_open_positions=1))

    assert decision.code == "max_positions"


def test_open_risk_of_the_positions_shrinks_the_new_size(world: World) -> None:
    # 0.8991 ETH with the stop at 2700: 280.69 USDC at risk, of the 299.81 allowed (3%).
    world.open_position(symbol=ETH, quantity="0.9", limit="3015", stop="2700", take_profit=None)

    row = _row(world, _decide(world, world.store_signal()))

    assert row.approved and _binding(row) == "open_risk"
    assert row.inputs["limited_by"] == "risk"
    assert row.risk_amount <= D(row.inputs["budgets"]["open_risk"])
    assert row.quantity == D("0.00666")  # 19.12 left: 19.12 / 2869.65 = 0.006664


def test_no_entry_when_the_open_risk_is_already_at_the_limit(world: World) -> None:
    world.open_position(symbol=ETH, quantity="1.2", limit="3015", stop="2700", take_profit=None)

    assert _decide(world, world.store_signal()).code == "budget_open_risk"


def test_entries_in_flight_keep_their_risk_reserved(world: World) -> None:
    world.prepare_entry(symbol=ETH, limit="3015", stop="2850", take_profit=None)  # risk 20

    row = _row(
        world,
        _decide(world, world.store_signal(), limits=_limits(world, max_open_risk_pct=D("1.1"))),
    )

    # 1.1% of 10 000 minus the 20 reserved: 90 to risk, 90 / 2869.65 = 0.031363
    assert _binding(row) == "open_risk"
    assert row.quantity == D("0.03136")


@pytest.mark.parametrize(("equity_a_day_ago", "approved"), [("10300", True), ("10320", False)])
def test_the_24h_loss_budget_shrinks_and_then_stops_entries(
    world: World, equity_a_day_ago: str, approved: bool
) -> None:
    world.clock.advance(timedelta(hours=25).total_seconds())  # the deposit is older
    _snapshot(world, equity_a_day_ago, hours_ago=24.5)

    decision = _decide(world, world.store_signal())

    if approved:
        # Loss 300 of the 309 allowed (3% of 10 300): 9 left, 9 / 2869.65 = 0.0031363
        row = _row(world, decision)
        assert (_binding(row), row.quantity) == ("daily", D("0.00313"))
        assert row.risk_amount <= D("9")
    else:
        assert decision.code == "budget_daily"


@pytest.mark.parametrize(("peak", "approved"), [("11650", True), ("11740", False)])
def test_flat_within_half_a_trade_of_the_drawdown_floor_no_entry_passes(
    world: World, peak: str, approved: bool
) -> None:
    # The floor is 85% of the peak: 97.50 or 21 below the equity; a trade risks 100.
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high=peak)

    decision = _decide(world, world.store_signal())

    if approved:
        assert _binding(_row(world, decision)) == "drawdown"
    else:
        assert decision.code == "budget_drawdown"


def test_exposure_to_one_asset_is_capped_across_strategies(world: World) -> None:
    world.open_position(strategy="other", quantity="0.04")  # about 3 592 USDC of BTC

    row = _row(world, _decide(world, world.store_signal()))

    assert row.approved and row.inputs["limited_by"] == "notional"
    exposure_after = D(row.inputs["exposure"]) + row.notional
    assert exposure_after <= D(row.inputs["equity"]) * D("0.40")


def test_no_entry_once_the_asset_exposure_is_full(world: World) -> None:
    world.open_position(strategy="other", quantity="0.045")  # about 4 041 USDC of BTC

    assert _decide(world, world.store_signal()).code == "max_exposure"


@pytest.mark.parametrize(("free", "quantity"), [("400", D("0.0022")), ("150", None)])
def test_cash_is_the_lower_of_the_books_and_the_account(
    world: World, free: str, quantity: Decimal | None
) -> None:
    market = MarketView(quotes=world.market().quotes, free_quote=D(free))

    decision = _decide(world, world.store_signal(), market=market)

    if quantity is None:
        assert decision.code == "no_cash"  # 150 free, 200 kept as reserve (2%)
    else:
        row = _row(world, decision)  # 400 - 200 of reserve: 200 / (90450 x 1.001)
        assert (row.quantity, row.inputs["limited_by"]) == (quantity, "cash")


def test_a_size_below_the_exchange_minimum_is_refused_not_rounded_up(world: World) -> None:
    limits = _limits(world, risk_per_trade_pct=D("0.0001"))  # 0.01 USDC per trade

    assert _decide(world, world.store_signal(), limits=limits).code == "below_minimum"


@pytest.mark.parametrize(("ask", "code"), [("87700", "below_stop"), ("93700", "target_reached")])
def test_prices_that_moved_past_the_stop_or_the_target(world: World, ask: str, code: str) -> None:
    world.exchange.set_quote(BTC, D(ask) - 10, D(ask))

    assert _decide(world, world.store_signal(take_profit="93600")).code == code


def test_without_the_price_of_a_held_position_the_decision_waits(world: World) -> None:
    world.open_position(symbol=ETH, quantity="0.5", limit="3015", stop="2850", take_profit=None)
    quotes = {BTC: world.exchange.fetch_quote(BTC)}  # no ETH: the equity is unknown

    decision = _decide(world, world.store_signal(), market=MarketView(quotes, D("10000")))

    assert (decision.approved, decision.retry, decision.decision_id) == (False, True, None)


# ---------------------------------------------------------------------- closes


def test_a_close_is_approved_even_with_the_kill_switch_on(world: World) -> None:
    position_id = world.open_position()
    _halt(world)

    decision = _decide(world, world.store_signal(action="close"), gate=Gate(reconciled=False))

    assert decision.approved and decision.kind is DecisionKind.CLOSE
    assert decision.position_id == position_id


def test_a_close_without_a_position_is_refused(world: World) -> None:
    assert _decide(world, world.store_signal(action="close")).code == "nothing_to_close"
