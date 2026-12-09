"""Enumerations shared by signals, risk, execution and persistence.

The values are stored in the database and exchanged over the wire: renaming a
value is a breaking change that needs a data migration.
"""

from __future__ import annotations

from enum import StrEnum


class Mode(StrEnum):
    """Trading mode. Paper is the default; live requires a double confirmation."""

    PAPER = "paper"
    TESTNET = "testnet"
    LIVE = "live"


class Action(StrEnum):
    """What a signal asks for."""

    BUY = "buy"  # open a long position
    SELL = "sell"  # open a short position (rejected on spot venues: v1 is long-only)
    CLOSE = "close"  # close the position held by the signal's strategy on that symbol


class EntryOrderType(StrEnum):
    """How a signal wants its entry executed (both become LIMIT IOC orders in v1)."""

    MARKET = "market"
    LIMIT = "limit"


_UNIT_SECONDS = {"m": 60, "h": 3_600, "d": 86_400, "w": 604_800}


class Timeframe(StrEnum):
    """Bar size of a strategy."""

    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H2 = "2h"
    H4 = "4h"
    H6 = "6h"
    H12 = "12h"
    D1 = "1d"
    W1 = "1w"

    @property
    def seconds(self) -> int:
        """Length of one bar in seconds."""
        return int(self.value[:-1]) * _UNIT_SECONDS[self.value[-1]]


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class PositionSide(StrEnum):
    LONG = "long"
    SHORT = "short"


class OrderType(StrEnum):
    """Exchange order types (Binance spot naming)."""

    MARKET = "market"
    LIMIT = "limit"
    LIMIT_MAKER = "limit_maker"
    STOP_LOSS = "stop_loss"
    STOP_LOSS_LIMIT = "stop_loss_limit"
    TAKE_PROFIT = "take_profit"
    TAKE_PROFIT_LIMIT = "take_profit_limit"


class TimeInForce(StrEnum):
    GTC = "gtc"
    IOC = "ioc"
    FOK = "fok"


class OrderRole(StrEnum):
    """Why an order exists. Encoded in the client order id as well."""

    ENTRY = "entry"
    EXIT = "exit"
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"


class OrderStatus(StrEnum):
    """Order lifecycle; see the state machine in docs/ARCHITECTURE.md."""

    INTENT = "intent"  # saved, not sent yet
    SUBMITTING = "submitting"  # being sent
    UNKNOWN = "unknown"  # sent, outcome unknown (timeout, 5xx, network): must be looked up
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"  # also IOC remainders: filled_quantity may be > 0
    NOT_FOUND = "not_found"  # looked up after a lost response and confirmed absent


PENDING_ORDER_STATUSES = frozenset({OrderStatus.INTENT})
ACTIVE_ORDER_STATUSES = frozenset(
    {
        OrderStatus.SUBMITTING,
        OrderStatus.UNKNOWN,
        OrderStatus.OPEN,
        OrderStatus.PARTIALLY_FILLED,
    }
)
TERMINAL_ORDER_STATUSES = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
        OrderStatus.NOT_FOUND,
    }
)


class PositionStatus(StrEnum):
    OPENING = "opening"  # slot reserved, entry in flight
    OPEN = "open"
    CLOSING = "closing"
    CLOSED = "closed"
    NEEDS_ATTENTION = "needs_attention"  # inconsistent state: blocks the slot until resolved


class CloseReason(StrEnum):
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    TRAILING_STOP = "trailing_stop"
    SIGNAL = "signal"
    MANUAL = "manual"
    KILL_SWITCH = "kill_switch"
    NOT_FILLED = "not_filled"  # the IOC entry expired without fills
    PROTECTION_FAILED = "protection_failed"  # filled, but the stop could not be placed
    RECONCILIATION = "reconciliation"


class SignalStatus(StrEnum):
    RECEIVED = "received"
    REJECTED = "rejected"
    APPROVED = "approved"
    PROCESSED = "processed"
    ERROR = "error"


class CommandStatus(StrEnum):
    PENDING_CONFIRMATION = "pending_confirmation"
    QUEUED = "queued"
    EXECUTING = "executing"
    DONE = "done"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class CommandName(StrEnum):
    """What a row of ``commands`` asks for. The engine executes the first five."""

    CLOSE = "close"  # args: symbol
    CLOSE_ALL = "closeall"
    CANCEL = "cancel"  # args: order_id
    MODE = "mode"  # args: target
    RESUME = "resume"  # args: pause, halt, drawdown (the blocks the user saw and confirmed)
    # Executed by the telegram process itself, after the confirmation.
    UNPAUSE = "unpause"
    RISK = "risk"  # args: key, value
    STRATEGY_ON = "strategy_on"  # args: strategy


ENGINE_COMMANDS = frozenset(
    {
        CommandName.CLOSE,
        CommandName.CLOSE_ALL,
        CommandName.CANCEL,
        CommandName.MODE,
        CommandName.RESUME,
    }
)


class NotificationStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class Priority(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class CapitalEventKind(StrEnum):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"
    ADJUSTMENT = "adjustment"
