"""Exact helpers for ``Decimal`` values.

``Decimal.normalize()`` and ``quantize()`` depend on the active context, whose
default precision (28 digits) can round long values silently. These helpers
work on the digit tuple or on the plain-text form instead, so they never round.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal


def canonical_str(value: Decimal) -> str:
    """Return ``value`` as plain text without trailing zeros: 100.50 -> '100.5', 1E+2 -> '100'."""
    if not value.is_finite():
        raise ValueError("NaN and infinity have no canonical form")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def canonical(value: Decimal) -> Decimal:
    """Return ``value`` without trailing zeros (equal value, exact)."""
    return Decimal(canonical_str(value))


def decimal_places(value: Decimal) -> int:
    """Number of significant digits after the decimal point (trailing zeros excluded)."""
    text = canonical_str(value)
    return len(text.split(".", 1)[1]) if "." in text else 0


def integer_digits(value: Decimal) -> int:
    """Number of digits before the decimal point (0 for values below 1)."""
    integer_part = canonical_str(abs(value)).split(".", 1)[0]
    return 0 if integer_part == "0" else len(integer_part)


DERIVED_PLACES = 12
_DERIVED_QUANTUM = Decimal(1).scaleb(-DERIVED_PLACES)


def floor_to_step(value: Decimal, step: Decimal) -> Decimal:
    """Largest multiple of ``step`` not above ``value`` (``value`` >= 0). A zero step means no grid.

    Used for quantities and prices sent to the exchange: rounding down never asks
    for more than intended (more size means more risk).
    """
    if value < 0:
        raise ValueError("floor_to_step expects a non-negative value")
    if step < 0:
        raise ValueError("step must not be negative")
    if step == 0:
        return canonical(value)
    units, _ = divmod(value, step)
    return canonical(units * step)


def is_multiple_of(value: Decimal, step: Decimal) -> bool:
    """True when ``value`` lies on the ``step`` grid (always true for a zero step)."""
    return step == 0 or value % step == 0


def derived(value: Decimal) -> Decimal:
    """Round a value obtained by division (averages, pro-rata costs) to 12 decimals, half-even.

    Sums and products of exchange values stay exact; only quotients are rounded,
    so they fit NUMERIC(38, 18) and compare reproducibly.
    """
    return canonical(value.quantize(_DERIVED_QUANTUM, rounding=ROUND_HALF_EVEN))
