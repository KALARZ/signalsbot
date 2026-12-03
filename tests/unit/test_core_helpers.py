"""Enums and exact decimal helpers."""

from __future__ import annotations

from decimal import Decimal

import pytest

from ksb.core.enums import (
    ACTIVE_ORDER_STATUSES,
    PENDING_ORDER_STATUSES,
    TERMINAL_ORDER_STATUSES,
    OrderStatus,
    Timeframe,
)
from ksb.core.numbers import canonical, canonical_str, decimal_places, integer_digits


def test_order_statuses_are_partitioned() -> None:
    groups = [PENDING_ORDER_STATUSES, ACTIVE_ORDER_STATUSES, TERMINAL_ORDER_STATUSES]
    assert set().union(*groups) == set(OrderStatus)
    assert sum(len(group) for group in groups) == len(OrderStatus)


@pytest.mark.parametrize(
    ("timeframe", "seconds"),
    [(Timeframe.M1, 60), (Timeframe.H1, 3_600), (Timeframe.H4, 14_400), (Timeframe.D1, 86_400)],
)
def test_timeframe_seconds(timeframe: Timeframe, seconds: int) -> None:
    assert timeframe.seconds == seconds


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("100.50", "100.5"),
        ("1E+2", "100"),
        ("0.000", "0"),
        ("-0", "0"),
        ("1E-18", "0.000000000000000001"),
        ("12345678901234567890.123456789012345678", "12345678901234567890.123456789012345678"),
    ],
)
def test_canonical_text_is_exact(value: str, text: str) -> None:
    assert canonical_str(Decimal(value)) == text
    assert canonical(Decimal(value)) == Decimal(value)


def test_canonical_does_not_round_long_values() -> None:
    # Decimal.normalize() would round this to the default 28-digit context precision.
    long_value = Decimal("12345678901234567890.123456789012345678")
    assert canonical(long_value) == long_value


@pytest.mark.parametrize(
    ("value", "places", "integers"),
    [("1.500", 1, 1), ("0.5", 1, 0), ("123", 0, 3), ("1E+2", 0, 3), ("-42.25", 2, 2)],
)
def test_digit_counts(value: str, places: int, integers: int) -> None:
    assert decimal_places(Decimal(value)) == places
    assert integer_digits(Decimal(value)) == integers


def test_non_finite_values_have_no_canonical_form() -> None:
    with pytest.raises(ValueError):
        canonical_str(Decimal("NaN"))
