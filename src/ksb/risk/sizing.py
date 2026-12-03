"""Position size from risk (docs/ARCHITECTURE.md §5.3). Pure functions, no I/O.

    limit price = worst price the IOC entry can execute at
    unit loss   = (limit - stop) + limit x fee + stop x (fee + stop slippage)
    quantity    = min(risk budget / unit loss, notional cap / limit,
                      cash / (limit x (1 + fee)), max quantity), rounded down to the lot step

Sizing on the limit price, not on the price in the signal, keeps the risk within
what was approved even when the entry executes at the worst price allowed. The
quantity is never rounded up: more size means more risk.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ksb.core.numbers import floor_to_step
from ksb.execution.adapters.base import SymbolRules

ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class SizeRequest:
    limit_price: Decimal
    stop: Decimal  # as it will be placed: already on the tick grid
    risk_budget: Decimal  # quote that may be lost if the stop executes
    notional_cap: Decimal  # quote that may be invested (per position and per asset)
    cash: Decimal  # quote available for this entry
    fee_rate: Decimal  # fraction: 0.001 = 0.1%
    stop_slippage: Decimal  # fraction


@dataclass(frozen=True, slots=True)
class Size:
    quantity: Decimal  # on the lot grid; zero when below the exchange minimums
    unit_loss: Decimal
    limited_by: str  # "risk" | "notional" | "cash" | "max_qty"
    candidates: dict[str, Decimal]  # quantity allowed by each constraint, before rounding
    below_minimum: str | None = None  # "min_qty" | "min_notional" when the quantity is zero

    @property
    def risk(self) -> Decimal:
        return self.quantity * self.unit_loss


def entry_limit_price(
    ask: Decimal,
    max_slippage: Decimal,
    tick_size: Decimal,
    *,
    signal_limit: Decimal | None = None,
) -> Decimal:
    """IOC limit: the ask plus the maximum slippage, never above a limit signal's own price.

    Rounded down to the tick: a lower limit can only buy less, never pay more.
    """
    limit = ask * (1 + max_slippage)
    if signal_limit is not None:
        limit = min(limit, signal_limit)
    return floor_to_step(limit, tick_size)


def unit_loss(limit_price: Decimal, stop: Decimal, fee_rate: Decimal, slippage: Decimal) -> Decimal:
    """Loss per unit if the entry executes at the limit and the exit at a slipped stop."""
    return (limit_price - stop) + limit_price * fee_rate + stop * (fee_rate + slippage)


def size_position(request: SizeRequest, rules: SymbolRules) -> Size:
    if request.stop >= request.limit_price:
        raise ValueError("the stop must be below the entry limit price")
    loss = unit_loss(request.limit_price, request.stop, request.fee_rate, request.stop_slippage)
    candidates = {
        "risk": max(request.risk_budget, ZERO) / loss,
        "notional": max(request.notional_cap, ZERO) / request.limit_price,
        "cash": max(request.cash, ZERO) / (request.limit_price * (1 + request.fee_rate)),
        "max_qty": rules.max_qty,
    }
    limited_by = min(candidates, key=lambda name: candidates[name])
    quantity = floor_to_step(candidates[limited_by], rules.step_size)
    below: str | None = None
    if quantity < rules.min_qty or quantity == 0:
        below = "min_qty"
    elif quantity * request.limit_price < rules.min_notional:
        below = "min_notional"
    if below is not None:
        quantity = ZERO
    return Size(quantity, loss, limited_by, candidates, below)
