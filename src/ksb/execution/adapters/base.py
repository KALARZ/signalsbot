"""The only door between the bot and an exchange.

Adapters speak in the normalized types below, never in raw exchange payloads,
and translate every failure into one of four exceptions whose meaning the
Execution Engine relies on:

- ``OrderRejected``: the exchange refused the order. It certainly does not exist.
- ``OrderOutcomeUnknown``: the order may or may not exist (timeout, network
  error, 5xx, "execution status unknown"). Never resend blindly: look it up.
- ``OrderNotFound``: the exchange states that the order does not exist (lookup)
  or is no longer open (cancel).
- ``ExchangeUnavailable``: a read or cancel failed without an answer. Retryable.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from ksb.core.enums import OrderSide, OrderStatus, OrderType, Timeframe, TimeInForce

#: Order statuses an exchange snapshot can report (``intent``/``submitting``/... are ours only).
EXCHANGE_STATUSES = frozenset(
    {
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.EXPIRED,
        OrderStatus.REJECTED,
    }
)


@dataclass(frozen=True, slots=True)
class SymbolRules:
    """Trading rules of one symbol (Binance ``exchangeInfo`` filters)."""

    symbol: str
    base: str
    quote: str
    trading: bool
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    market_step_size: Decimal
    market_min_qty: Decimal
    market_max_qty: Decimal
    min_notional: Decimal
    apply_min_notional_to_market: bool
    order_types: frozenset[str]
    oco_allowed: bool

    @property
    def stop_market_allowed(self) -> bool:
        """True when a stop can be a market order (``STOP_LOSS``) instead of a stop-limit."""
        return "STOP_LOSS" in self.order_types


@dataclass(frozen=True, slots=True)
class Quote:
    """Best bid and ask."""

    symbol: str
    bid: Decimal
    ask: Decimal
    ts: datetime


@dataclass(frozen=True, slots=True)
class Candle:
    """One closed bar. ``open_time`` is when the bar starts (UTC); volume is in the base asset."""

    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


#: Most bars one ``fetch_candles`` call returns (Binance's limit per request).
MAX_CANDLES = 1000


@dataclass(frozen=True, slots=True)
class ExecutedTrade:
    """One execution of an order, with its commission."""

    trade_id: str
    exchange_order_id: str
    symbol: str
    side: OrderSide
    price: Decimal
    quantity: Decimal
    quote_quantity: Decimal
    fee: Decimal
    fee_asset: str
    is_maker: bool
    ts: datetime


@dataclass(frozen=True, slots=True)
class OrderSnapshot:
    """State of an order as reported by the exchange."""

    client_order_id: str
    exchange_order_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    status: OrderStatus
    quantity: Decimal
    filled_quantity: Decimal
    cumulative_quote: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    list_client_order_id: str | None
    exchange_list_id: str | None
    ts: datetime
    trades: tuple[ExecutedTrade, ...] = field(default=())

    def __post_init__(self) -> None:
        if self.status not in EXCHANGE_STATUSES:
            raise ValueError(f"{self.status} is not an exchange order status")


@dataclass(frozen=True, slots=True)
class Balance:
    """Balance of one asset."""

    asset: str
    free: Decimal
    locked: Decimal

    @property
    def total(self) -> Decimal:
        return self.free + self.locked


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """A single order to place. Prices and quantities are already on the exchange grid."""

    client_order_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    quantity: Decimal
    price: Decimal | None = None
    stop_price: Decimal | None = None
    time_in_force: TimeInForce | None = None


@dataclass(frozen=True, slots=True)
class OcoRequest:
    """Protective OCO for a long position: take profit above the market, stop below."""

    list_client_order_id: str
    symbol: str
    quantity: Decimal
    take_profit_client_order_id: str
    take_profit_price: Decimal
    stop_client_order_id: str
    stop_price: Decimal
    stop_limit_price: Decimal | None  # None: stop-market (STOP_LOSS); else STOP_LOSS_LIMIT GTC
    side: OrderSide = OrderSide.SELL


class RejectReason(StrEnum):
    """Why the exchange refused an order."""

    INSUFFICIENT_BALANCE = "insufficient_balance"
    WOULD_TRIGGER_IMMEDIATELY = "would_trigger_immediately"  # stop already crossed
    WOULD_MATCH_IMMEDIATELY = "would_match_immediately"  # limit-maker would take
    FILTER = "filter"  # price, quantity or notional outside the symbol rules
    RATE_LIMIT = "rate_limit"
    AUTH = "auth"
    CLOCK = "clock"  # timestamp outside the exchange's window: not processed, clock resynced
    OTHER = "other"


class ExchangeError(Exception):
    """Base class of adapter errors."""


class ExchangeUnavailable(ExchangeError):
    """No answer (network, timeout, 5xx, rate limit) for a read or a cancel. Retryable."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class RateLimited(ExchangeUnavailable):
    """HTTP 429: slow down for ``retry_after`` seconds."""


class IpBanned(ExchangeUnavailable):
    """HTTP 418: the IP is banned for ``retry_after`` seconds. Stop all activity."""


class OrderOutcomeUnknown(ExchangeError):
    """The order may have been accepted: look it up by client order id before doing anything."""


class OrderRejected(ExchangeError):
    """The exchange refused the order: it certainly does not exist."""

    def __init__(
        self,
        message: str,
        *,
        reason: RejectReason,
        code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.code = code
        self.retry_after = retry_after  # rate limits: seconds to wait before the next request


class OrderNotFound(ExchangeError):
    """The exchange states that the order does not exist, or (on cancel) is no longer open."""


class BrokerAdapter(ABC):
    """Exchange interface used by the Execution Engine, the reconciler and the guardian."""

    venue: str

    @abstractmethod
    def load_rules(self, symbols: Sequence[str]) -> dict[str, SymbolRules]:
        """Return the trading rules of ``symbols``."""

    @abstractmethod
    def fetch_quote(self, symbol: str) -> Quote:
        """Return the best bid and ask."""

    @abstractmethod
    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]:
        """Closed bars, oldest first, at most ``limit`` (up to ``MAX_CANDLES``).

        From the first bar that opens at or after ``start`` when given, else the latest
        ones. The bar still open is never returned.
        """

    @abstractmethod
    def fetch_balances(self) -> dict[str, Balance]:
        """Return the non-zero balances of the account."""

    @abstractmethod
    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        """Place one order. Raises ``OrderRejected`` or ``OrderOutcomeUnknown`` on failure."""

    @abstractmethod
    def place_oco(self, request: OcoRequest) -> tuple[OrderSnapshot, OrderSnapshot]:
        """Place a protective OCO. Returns ``(take_profit_leg, stop_leg)``."""

    @abstractmethod
    def fetch_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        """Look an order up by client order id. Raises ``OrderNotFound`` if it does not exist."""

    @abstractmethod
    def cancel_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        """Cancel an open order. Raises ``OrderNotFound`` if it is not open (any more)."""

    @abstractmethod
    def cancel_order_list(self, symbol: str, list_client_order_id: str) -> list[OrderSnapshot]:
        """Cancel both legs of an OCO. Raises ``OrderNotFound`` if the list is not open."""

    @abstractmethod
    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]:
        """Return the open orders of ``symbol``, or of the whole account."""

    @abstractmethod
    def fetch_order_trades(self, symbol: str, exchange_order_id: str) -> list[ExecutedTrade]:
        """Return the executions of one order."""
