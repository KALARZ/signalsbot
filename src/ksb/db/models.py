"""Database schema (SQLAlchemy 2.0). Rationale and diagrams in docs/DATABASE.md.

Invariants enforced by the database itself, so they hold even when two
processes race:

- a signal is stored once per (source, signal_id)          -> signals.dedup_key UNIQUE
- one non-closed position per (mode, venue, strategy, symbol) -> partial unique index
- one row per exchange order and per exchange trade          -> UNIQUE client_order_id / trade id
- a single system_state row                                  -> CHECK (id = 1)

Every operational table carries ``mode`` (paper/testnet/live): queries must
always filter on it.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, MappedColumn, mapped_column

from ksb.core.enums import (
    Action,
    CapitalEventKind,
    CloseReason,
    CommandStatus,
    EntryOrderType,
    Mode,
    NotificationStatus,
    OrderRole,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    PositionStatus,
    Priority,
    SignalStatus,
    Timeframe,
    TimeInForce,
)
from ksb.core.signal import Signal
from ksb.core.timeutil import utcnow
from ksb.db.types import BigIntId, DecimalType, JSONType, UTCDateTime, str_enum

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {Decimal: DecimalType(), datetime: UTCDateTime()}


IdPk = Annotated[int, mapped_column(BigIntId, primary_key=True, autoincrement=True)]
CreatedAt = Annotated[datetime, mapped_column(default=utcnow)]
UpdatedAt = Annotated[datetime, mapped_column(default=utcnow, onupdate=utcnow)]
VenueName = Annotated[str, mapped_column(String(32))]
SymbolName = Annotated[str, mapped_column(String(32))]
StrategyName = Annotated[str, mapped_column(String(64))]
Actor = Annotated[str, mapped_column(String(64))]

ZERO = Decimal(0)


def _fk(target: str, *, nullable: bool = True) -> MappedColumn[Any]:
    return mapped_column(BigIntId, ForeignKey(target), nullable=nullable, index=True)


def _postgres_only(constraint: CheckConstraint) -> CheckConstraint:
    """Numeric CHECKs run on PostgreSQL only: on SQLite decimals are stored as text."""
    constraint.ddl_if(dialect="postgresql")
    return constraint


class SignalRecord(Base):
    """Every signal received, valid or not: the start of the audit trail."""

    __tablename__ = "signals"

    id: Mapped[IdPk]
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"))
    dedup_key: Mapped[str] = mapped_column(String(64), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(48))
    external_id: Mapped[str] = mapped_column(String(128))
    strategy: Mapped[StrategyName]
    symbol: Mapped[SymbolName]
    action: Mapped[Action] = mapped_column(str_enum(Action, "action"))
    order_type: Mapped[EntryOrderType] = mapped_column(str_enum(EntryOrderType, "order_type"))
    price: Mapped[Decimal | None]
    stop_loss: Mapped[Decimal | None]
    take_profit: Mapped[Decimal | None]
    trailing_stop_pct: Mapped[Decimal | None]
    timeframe: Mapped[Timeframe] = mapped_column(str_enum(Timeframe, "timeframe"))
    signal_ts: Mapped[datetime]
    expires_at: Mapped[datetime | None]
    meta: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONType)  # secrets stripped
    received_at: Mapped[CreatedAt]
    status: Mapped[SignalStatus] = mapped_column(
        str_enum(SignalStatus, "status"), default=SignalStatus.RECEIVED
    )
    status_reason: Mapped[str | None] = mapped_column(String(500))
    processed_at: Mapped[datetime | None]

    __table_args__ = (
        Index("ix_signals_status_received_at", "status", "received_at"),
        Index("ix_signals_fingerprint_received_at", "fingerprint", "received_at"),
    )

    @classmethod
    def from_signal(
        cls, signal: Signal, mode: Mode, raw_payload: dict[str, Any] | None = None
    ) -> SignalRecord:
        """Build the row for a normalized signal (status ``received``)."""
        return cls(
            mode=mode,
            dedup_key=signal.dedup_key,
            fingerprint=signal.fingerprint,
            source=signal.source,
            external_id=signal.signal_id,
            strategy=signal.strategy,
            symbol=signal.symbol,
            action=signal.action,
            order_type=signal.order_type,
            price=signal.price,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
            trailing_stop_pct=signal.trailing_stop_pct,
            timeframe=signal.timeframe,
            signal_ts=signal.timestamp,
            expires_at=signal.expires_at,
            meta=dict(signal.metadata),
            raw_payload=raw_payload,
            status=SignalStatus.RECEIVED,
        )

    def to_signal(self) -> Signal:
        """Rebuild the normalized signal from the row."""
        return Signal(
            signal_id=self.external_id,
            source=self.source,
            strategy=self.strategy,
            symbol=self.symbol,
            action=self.action,
            order_type=self.order_type,
            price=self.price,
            stop_loss=self.stop_loss,
            take_profit=self.take_profit,
            trailing_stop_pct=self.trailing_stop_pct,
            timeframe=self.timeframe,
            timestamp=self.signal_ts,
            expires_at=self.expires_at,
            metadata=self.meta,
        )


class RiskDecision(Base):
    """Outcome of the Risk Manager for one signal or command, with every input it used."""

    __tablename__ = "risk_decisions"

    id: Mapped[IdPk]
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"))
    signal_id: Mapped[int | None] = _fk("signals.id")
    command_id: Mapped[int | None] = _fk("commands.id")
    decided_at: Mapped[CreatedAt]
    approved: Mapped[bool] = mapped_column(Boolean)
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSONType)  # [{check, passed, detail}]
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONType)  # equity, open risk, prices, limits
    equity: Mapped[Decimal | None]
    risk_amount: Mapped[Decimal | None]
    risk_pct: Mapped[Decimal | None]
    quantity: Mapped[Decimal | None]
    entry_price: Mapped[Decimal | None]  # worst-case entry (IOC limit) price used for sizing
    stop_loss: Mapped[Decimal | None]
    take_profit: Mapped[Decimal | None]
    notional: Mapped[Decimal | None]
    config_hash: Mapped[str] = mapped_column(String(64))

    __table_args__ = (
        CheckConstraint("signal_id IS NOT NULL OR command_id IS NOT NULL", name="has_origin"),
    )


class Position(Base):
    """A position of one strategy on one symbol. Quantity is net of base-asset fees."""

    __tablename__ = "positions"

    id: Mapped[IdPk]
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"))
    venue: Mapped[VenueName]
    strategy: Mapped[StrategyName]
    symbol: Mapped[SymbolName]
    side: Mapped[PositionSide] = mapped_column(str_enum(PositionSide, "side"))
    status: Mapped[PositionStatus] = mapped_column(
        str_enum(PositionStatus, "status"), default=PositionStatus.OPENING
    )
    quantity: Mapped[Decimal] = mapped_column(default=ZERO)
    avg_entry_price: Mapped[Decimal | None]  # cost basis / quantity: fees included
    initial_stop_loss: Mapped[Decimal | None]  # for R multiples
    stop_loss: Mapped[Decimal | None]  # current protective stop
    take_profit: Mapped[Decimal | None]
    trailing_stop_pct: Mapped[Decimal | None]
    trail_high: Mapped[Decimal | None]  # highest bid since entry, for the trailing stop
    risk_amount: Mapped[Decimal | None]  # quote amount at risk when opened
    cost_basis_quote: Mapped[Decimal] = mapped_column(default=ZERO)  # quote paid for the held qty
    entry_fees_quote: Mapped[Decimal] = mapped_column(default=ZERO)
    exit_fees_quote: Mapped[Decimal] = mapped_column(default=ZERO)
    realized_pnl: Mapped[Decimal] = mapped_column(default=ZERO)  # net of fees, quote currency
    dust_quantity: Mapped[Decimal] = mapped_column(default=ZERO)  # left over below the lot step
    opened_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    close_reason: Mapped[CloseReason | None] = mapped_column(str_enum(CloseReason, "close_reason"))
    open_signal_id: Mapped[int | None] = _fk("signals.id")
    close_signal_id: Mapped[int | None] = _fk("signals.id")
    risk_decision_id: Mapped[int | None] = _fk("risk_decisions.id")
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]
    version: Mapped[int] = mapped_column(Integer)

    __mapper_args__ = {"version_id_col": version}
    __table_args__ = (
        # Final barrier against double entries: one live slot per strategy and symbol.
        Index(
            "uq_positions_active_slot",
            "mode",
            "venue",
            "strategy",
            "symbol",
            unique=True,
            sqlite_where=text("status <> 'closed'"),
            postgresql_where=text("status <> 'closed'"),
        ),
        Index("ix_positions_mode_status", "mode", "status"),
        CheckConstraint("status <> 'closed' OR closed_at IS NOT NULL", name="closed_has_timestamp"),
        _postgres_only(CheckConstraint("quantity >= 0", name="quantity_non_negative")),
        _postgres_only(CheckConstraint("dust_quantity >= 0", name="dust_non_negative")),
    )


class Order(Base):
    """An order sent (or about to be sent) to the exchange. Saved before sending."""

    __tablename__ = "orders"

    id: Mapped[IdPk]
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"))
    venue: Mapped[VenueName]
    symbol: Mapped[SymbolName]
    client_order_id: Mapped[str] = mapped_column(String(36), unique=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64))
    list_client_order_id: Mapped[str | None] = mapped_column(String(36), index=True)  # OCO list
    exchange_order_list_id: Mapped[str | None] = mapped_column(String(64))
    position_id: Mapped[int] = _fk("positions.id", nullable=False)
    risk_decision_id: Mapped[int | None] = _fk("risk_decisions.id")
    role: Mapped[OrderRole] = mapped_column(str_enum(OrderRole, "role"))
    side: Mapped[OrderSide] = mapped_column(str_enum(OrderSide, "side"))
    order_type: Mapped[OrderType] = mapped_column(str_enum(OrderType, "order_type"))
    time_in_force: Mapped[TimeInForce | None] = mapped_column(
        str_enum(TimeInForce, "time_in_force")
    )
    quantity: Mapped[Decimal]
    price: Mapped[Decimal | None]
    stop_price: Mapped[Decimal | None]
    trailing_delta_bips: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[OrderStatus] = mapped_column(
        str_enum(OrderStatus, "status"), default=OrderStatus.INTENT
    )
    filled_quantity: Mapped[Decimal] = mapped_column(default=ZERO)
    avg_fill_price: Mapped[Decimal | None]
    fees_quote: Mapped[Decimal] = mapped_column(default=ZERO)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error_code: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[CreatedAt]
    submitted_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]
    last_checked_at: Mapped[datetime | None]
    updated_at: Mapped[UpdatedAt]
    version: Mapped[int] = mapped_column(Integer)

    __mapper_args__ = {"version_id_col": version}
    __table_args__ = (
        Index("ix_orders_status", "status"),
        Index("ix_orders_mode_symbol_status", "mode", "symbol", "status"),
        _postgres_only(CheckConstraint("quantity > 0", name="quantity_positive")),
        _postgres_only(
            CheckConstraint(
                "filled_quantity >= 0 AND filled_quantity <= quantity",
                name="filled_within_quantity",
            )
        ),
    )


class Fill(Base):
    """One execution reported by the exchange. Ingesting the same trade twice is a no-op."""

    __tablename__ = "fills"

    id: Mapped[IdPk]
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"))
    venue: Mapped[VenueName]
    symbol: Mapped[SymbolName]
    order_id: Mapped[int] = _fk("orders.id", nullable=False)
    exchange_trade_id: Mapped[str] = mapped_column(String(64))
    price: Mapped[Decimal]
    quantity: Mapped[Decimal]
    quote_quantity: Mapped[Decimal]
    fee: Mapped[Decimal]
    fee_asset: Mapped[str] = mapped_column(String(16))
    fee_quote: Mapped[Decimal | None]  # fee converted to the quote currency at fill time
    is_maker: Mapped[bool] = mapped_column(Boolean)
    filled_at: Mapped[datetime]
    created_at: Mapped[CreatedAt]

    __table_args__ = (
        Index(
            "uq_fills_exchange_trade", "mode", "venue", "symbol", "exchange_trade_id", unique=True
        ),
        _postgres_only(
            CheckConstraint("price > 0 AND quantity > 0", name="positive_price_quantity")
        ),
        _postgres_only(CheckConstraint("fee >= 0", name="fee_non_negative")),
    )


class EquitySnapshot(Base):
    """Periodic equity measurement, by the engine and independently by the guardian."""

    __tablename__ = "equity_snapshots"

    id: Mapped[IdPk]
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"))
    ts: Mapped[datetime]
    source: Mapped[str] = mapped_column(String(16))  # "engine" | "guardian"
    equity: Mapped[Decimal]
    cash: Mapped[Decimal]
    positions_value: Mapped[Decimal]
    unrealized_pnl: Mapped[Decimal]
    realized_pnl_total: Mapped[Decimal]
    high_water_mark: Mapped[Decimal]
    drawdown_pct: Mapped[Decimal]

    __table_args__ = (Index("ix_equity_snapshots_mode_ts", "mode", "ts"),)


class CapitalEvent(Base):
    """Deposits, withdrawals and allocation changes: kept apart so they never count as PnL."""

    __tablename__ = "capital_events"

    id: Mapped[IdPk]
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"))
    ts: Mapped[CreatedAt]
    kind: Mapped[CapitalEventKind] = mapped_column(str_enum(CapitalEventKind, "kind"))
    amount: Mapped[Decimal]  # signed, quote currency
    asset: Mapped[str] = mapped_column(String(16))
    actor: Mapped[Actor]
    note: Mapped[str | None] = mapped_column(String(500))


class SystemState(Base):
    """Single row with the trading mode and everything that can block new entries."""

    __tablename__ = "system_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False, default=1)
    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"), default=Mode.PAPER)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)  # /pause
    paused_at: Mapped[datetime | None]
    paused_by: Mapped[str | None] = mapped_column(String(64))
    halted_until: Mapped[datetime | None]  # kill switch on 24h / 7d loss limits
    halt_reason: Mapped[str | None] = mapped_column(String(200))
    locked: Mapped[bool] = mapped_column(Boolean, default=False)  # max drawdown: manual reset
    locked_at: Mapped[datetime | None]
    lock_reason: Mapped[str | None] = mapped_column(String(200))
    updated_at: Mapped[UpdatedAt]
    updated_by: Mapped[str] = mapped_column(String(64), default="system")
    version: Mapped[int] = mapped_column(Integer)

    __mapper_args__ = {"version_id_col": version}
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    def entries_allowed(self, now: datetime) -> bool:
        """True when nothing blocks new positions. Exits are always allowed."""
        if self.paused or self.locked:
            return False
        return self.halted_until is None or now >= self.halted_until


class Command(Base):
    """A request from Telegram, executed by the engine (or the guardian). Expires if stale."""

    __tablename__ = "commands"

    id: Mapped[IdPk]
    created_at: Mapped[CreatedAt]
    user_id: Mapped[int] = mapped_column(BigInteger)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(32))
    args: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    status: Mapped[CommandStatus] = mapped_column(
        str_enum(CommandStatus, "status"), default=CommandStatus.QUEUED
    )
    requires_confirmation: Mapped[bool] = mapped_column(Boolean, default=False)
    confirmation_token: Mapped[str | None] = mapped_column(String(32), unique=True)
    confirmed_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    error: Mapped[str | None] = mapped_column(String(500))

    __table_args__ = (Index("ix_commands_status_created_at", "status", "created_at"),)


class Notification(Base):
    """Outbox of Telegram messages, drained (with retries) by the telegram process."""

    __tablename__ = "notifications"

    id: Mapped[IdPk]
    created_at: Mapped[CreatedAt]
    priority: Mapped[Priority] = mapped_column(str_enum(Priority, "priority"))
    kind: Mapped[str] = mapped_column(String(32))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[NotificationStatus] = mapped_column(
        str_enum(NotificationStatus, "status"), default=NotificationStatus.PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sent_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(500))
    throttle_key: Mapped[str | None] = mapped_column(String(64))  # collapses repeated alerts

    __table_args__ = (Index("ix_notifications_status_created_at", "status", "created_at"),)


class Event(Base):
    """Append-only audit log of state changes: who did what, and when."""

    __tablename__ = "events"

    id: Mapped[IdPk]
    ts: Mapped[CreatedAt]
    mode: Mapped[Mode | None] = mapped_column(str_enum(Mode, "mode"))
    actor: Mapped[Actor]  # "engine", "guardian", "telegram:<user id>", "api", ...
    event_type: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str | None] = mapped_column(String(32))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    data: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)

    __table_args__ = (
        Index("ix_events_ts", "ts"),
        Index("ix_events_entity", "entity_type", "entity_id"),
    )


class Heartbeat(Base):
    """Liveness of each process, watched by the guardian."""

    __tablename__ = "heartbeats"

    component: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))  # e.g. "running", "reconciling", "degraded"
    started_at: Mapped[datetime]
    last_beat_at: Mapped[datetime]
    pid: Mapped[int | None] = mapped_column(Integer)
    app_version: Mapped[str | None] = mapped_column(String(32))
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)


class RuntimeSetting(Base):
    """Values changed at runtime (/risk, /strategies), always within the YAML hard caps."""

    __tablename__ = "runtime_settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[UpdatedAt]
    updated_by: Mapped[Actor]
