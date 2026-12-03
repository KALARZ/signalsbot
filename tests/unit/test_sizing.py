"""Position size from risk: exact values, worked out by hand from the formula in §5.3."""

from __future__ import annotations

from decimal import Decimal

import pytest

from ksb.risk.sizing import SizeRequest, entry_limit_price, size_position, unit_loss
from tests.support.factories import rules

D = Decimal
FEE = D("0.001")
SLIPPAGE = D("0.005")


def _request(**overrides: Decimal) -> SizeRequest:
    values = {
        "limit_price": D("90450"),
        "stop": D("88200"),
        "risk_budget": D("100"),
        "notional_cap": D("3000"),
        "cash": D("9800"),
        "fee_rate": FEE,
        "stop_slippage": SLIPPAGE,
    }
    values.update(overrides)
    return SizeRequest(**values)


def test_limit_price_is_the_ask_plus_slippage_rounded_down_to_the_tick() -> None:
    assert entry_limit_price(D("90000"), SLIPPAGE, D("0.01")) == D("90450")
    assert entry_limit_price(D("90000.03"), SLIPPAGE, D("0.01")) == D("90450.03")  # .03015


def test_limit_signal_never_pays_more_than_its_own_price() -> None:
    limit = entry_limit_price(D("90000"), SLIPPAGE, D("0.01"), signal_limit=D("90100"))
    assert limit == D("90100")


def test_unit_loss_counts_the_stop_distance_the_fees_and_a_slipped_stop() -> None:
    # 2250 to the stop + 90.45 entry fee + 88200 x (0.1% fee + 0.5% slippage) = 529.2
    assert unit_loss(D("90450"), D("88200"), FEE, SLIPPAGE) == D("2869.65")


def test_notional_cap_binds_before_the_risk_budget() -> None:
    size = size_position(_request(), rules())

    # risk: 100 / 2869.65 = 0.034847; notional: 3000 / 90450 = 0.0331675
    assert (size.quantity, size.limited_by) == (D("0.03316"), "notional")
    assert size.risk == D("95.157594")  # 0.95% of 10000: below the 1% allowed


def test_risk_budget_binds_and_is_never_exceeded() -> None:
    size = size_position(_request(notional_cap=D("4000")), rules())

    assert (size.quantity, size.limited_by) == (D("0.03484"), "risk")
    assert size.risk <= D("100")


def test_cash_binds_with_the_entry_fee_included() -> None:
    size = size_position(_request(cash=D("1000")), rules())

    # 1000 / (90450 x 1.001) = 0.0110445
    assert (size.quantity, size.limited_by) == (D("0.01104"), "cash")


@pytest.mark.parametrize(
    ("budget", "min_qty", "reason"),
    [
        (D("0.1"), D("0.00001"), "min_notional"),  # 0.00003 BTC = 2.71 USDC, minimum 5
        (D("1"), D("0.001"), "min_qty"),  # 0.00034 BTC, minimum 0.001
        (D("0"), D("0.00001"), "min_qty"),
    ],
)
def test_below_the_exchange_minimums_the_size_is_zero_never_rounded_up(
    budget: Decimal, min_qty: Decimal, reason: str
) -> None:
    size = size_position(_request(risk_budget=budget), rules(min_qty=min_qty))

    assert (size.quantity, size.below_minimum) == (D(0), reason)


def test_risk_stays_within_budget_whatever_the_stop() -> None:
    for stop in (D("90000"), D("89500"), D("88200"), D("85000"), D("72360")):
        for budget in (D("7"), D("33.3"), D("100"), D("250")):
            size = size_position(
                _request(stop=stop, risk_budget=budget, notional_cap=D("1e9")), rules()
            )
            assert size.risk <= budget


def test_a_stop_at_or_above_the_limit_price_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        size_position(_request(stop=D("90450")), rules())
