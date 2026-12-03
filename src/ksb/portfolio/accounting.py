"""Position accounting from fills, with the average-cost method.

- Buy fills raise the held quantity by the amount received (net of a commission
  paid in the base asset) and the cost basis by the quote paid (plus a
  commission paid in quote or in a third asset, valued in quote).
- Sell fills realize ``proceeds - cost of the quantity sold``; proceeds are net
  of the commission.

Sums and products are exact; only the pro-rata cost of a partial sale and the
average price are rounded (12 decimals).
"""

from __future__ import annotations

from decimal import Decimal

from ksb.core.enums import OrderSide
from ksb.core.numbers import derived
from ksb.db.models import Position
from ksb.execution.adapters.base import ExecutedTrade

ZERO = Decimal(0)


def fee_in_quote(
    trade: ExecutedTrade, *, base: str, quote: str, third_asset_price: Decimal | None
) -> Decimal | None:
    """Commission valued in the quote currency, or ``None`` if a third-asset price is missing."""
    if trade.fee == 0:
        return ZERO
    if trade.fee_asset == quote:
        return trade.fee
    if trade.fee_asset == base:
        return trade.fee * trade.price
    return None if third_asset_price is None else trade.fee * third_asset_price


def apply_trade(
    position: Position,
    trade: ExecutedTrade,
    *,
    base: str,
    quote: str,
    fee_quote: Decimal | None,
) -> Decimal:
    """Update ``position`` with one execution. Returns the PnL realized by it (0 for buys)."""
    fee_base = trade.fee if trade.fee_asset == base else ZERO
    fee_cost = _fee_outside_base(trade, quote=quote, base=base, fee_quote=fee_quote)
    if trade.side is OrderSide.BUY:
        received = trade.quantity - fee_base
        position.quantity += received
        position.cost_basis_quote += trade.quote_quantity + fee_cost
        position.entry_fees_quote += fee_quote or ZERO
        position.avg_entry_price = (
            derived(position.cost_basis_quote / position.quantity)
            if position.quantity > 0
            else None
        )
        return ZERO
    sold = min(trade.quantity + fee_base, position.quantity)
    proceeds = trade.quote_quantity - fee_cost
    if sold >= position.quantity:
        cost = position.cost_basis_quote
    else:
        cost = derived(position.cost_basis_quote * sold / position.quantity)
    realized = proceeds - cost
    position.quantity -= sold
    position.cost_basis_quote -= cost
    position.realized_pnl += realized
    position.exit_fees_quote += fee_quote or ZERO
    return realized


def write_off_dust(position: Position) -> Decimal:
    """Close the books on a remainder too small to trade: it is treated as lost.

    Returns the (negative) PnL booked. The quantity moves to ``dust_quantity``.
    """
    loss = -position.cost_basis_quote
    position.dust_quantity += position.quantity
    position.quantity = ZERO
    position.realized_pnl += loss
    position.cost_basis_quote = ZERO
    return loss


def _fee_outside_base(
    trade: ExecutedTrade, *, quote: str, base: str, fee_quote: Decimal | None
) -> Decimal:
    if trade.fee_asset == quote:
        return trade.fee
    if trade.fee_asset == base:
        return ZERO
    return fee_quote or ZERO
