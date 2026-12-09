"""What the bot reads and writes in the database. Synchronous: the bot runs it in a thread.

The bot holds no exchange keys and never sends an order: what needs the exchange is
a command for the engine (runtime/commands.py). By itself it writes only:

- the pause (/pause, and /resume when only the pause is in force): a flag in the
  database that the engine respects and the guardian enforces, even with the
  engine stuck or stopped;
- after a confirmation, the risk limits (within the hard caps) and the strategies
  switched on. A strategy is switched off at once: that only stops its entries;
- the commands for the engine and their confirmations, its heartbeat, the outbox.

A confirmation is a row of ``commands`` waiting for a tap: the button carries a
random one-time token, valid for 60 seconds and only for the user who gave the
command. Every step (confirmed, queued, taken by the engine, expired, cancelled) is
a conditional update of the status, so two taps, or a tap and the expiry, cannot
both succeed.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ksb.config.settings import ADJUSTABLE_LIMITS, RiskLimits, Settings, effective_limits
from ksb.core.enums import (
    ENGINE_COMMANDS,
    CommandName,
    CommandStatus,
    Mode,
    NotificationStatus,
    PositionStatus,
    Priority,
)
from ksb.core.timeutil import Clock
from ksb.db.models import (
    Command,
    EquitySnapshot,
    Heartbeat,
    Notification,
    Order,
    Position,
)
from ksb.db.session import Database, rows_updated, system_state
from ksb.observability.audit import notify, record_event
from ksb.observability.heartbeat import beat
from ksb.portfolio.equity import HELD_STATUSES, capital_flows
from ksb.risk.limits import limit_overrides, set_limit
from ksb.runtime import admin
from ksb.telegram_bot import texts
from ksb.validation.strategies import set_strategy_enabled, strategy_enabled

COMPONENT = "telegram"
CONFIRM_SECONDS = 60
QUEUE_SECONDS = 60  # an engine command not taken within this time expires
DAILY_REPORT_KIND = "daily_report"
OUTBOX_BATCH = 50
ZERO = Decimal(0)
HUNDRED = Decimal(100)
PERIODS = ("oggi", "settimana", "mese")


# ====================================================================== views


@dataclass(frozen=True, slots=True)
class Blocks:
    paused: bool
    paused_at: datetime | None
    halted_until: datetime | None  # only while in force
    halt_reason: str | None
    locked: bool
    lock_reason: str | None

    @property
    def any(self) -> bool:
        return self.paused or self.halted_until is not None or self.locked


@dataclass(frozen=True, slots=True)
class ProcessView:
    component: str
    status: str
    age_seconds: int


@dataclass(frozen=True, slots=True)
class StatusView:
    mode: Mode
    blocks: Blocks
    processes: tuple[ProcessView, ...]
    engine: dict[str, Any]  # details of the engine's heartbeat: exchange, reconciliation
    equity: Decimal | None
    equity_at: datetime | None
    drawdown_pct: Decimal | None
    positions: int
    open_orders: int


@dataclass(frozen=True, slots=True)
class BalanceView:
    mode: Mode
    capital: admin.CapitalView
    equity: Decimal | None
    equity_at: datetime | None
    balances: dict[str, tuple[Decimal, Decimal]]  # asset -> (free, locked), from the engine
    balances_at: datetime | None


@dataclass(frozen=True, slots=True)
class PositionView:
    id: int
    symbol: str
    strategy: str
    status: PositionStatus
    quantity: Decimal
    avg_entry_price: Decimal | None
    cost_basis: Decimal
    stop_loss: Decimal | None
    take_profit: Decimal | None
    trailing_stop_pct: Decimal | None


@dataclass(frozen=True, slots=True)
class OrderView:
    id: int
    symbol: str
    role: str
    side: str
    order_type: str
    quantity: Decimal
    filled: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    status: str


@dataclass(frozen=True, slots=True)
class PnlView:
    mode: Mode
    period: str
    since: datetime
    realized: Decimal
    trades: int
    wins: int
    losses: int
    equity: Decimal | None
    change: Decimal | None  # equity change in the period, deposits and withdrawals excluded
    change_pct: Decimal | None


@dataclass(frozen=True, slots=True)
class StrategyView:
    name: str
    enabled: bool
    changed: bool  # switched from Telegram: differs from the file


@dataclass(frozen=True, slots=True)
class LimitView:
    key: str
    value: Decimal | int
    file_value: Decimal | int
    cap: Decimal | int


@dataclass(frozen=True, slots=True)
class Pending:
    command_id: int
    token: str
    expires_at: datetime


class Step(StrEnum):
    SECOND = "second"  # first of two confirmations: a new token was issued
    QUEUED = "queued"  # handed to the engine
    DONE = "done"  # executed here
    FAILED = "failed"  # executed here, and refused
    EXPIRED = "expired"
    USED = "used"  # already confirmed, cancelled or expired
    NOT_YOURS = "not_yours"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Confirmed:
    step: Step
    command_id: int | None = None
    name: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    token: str | None = None  # the new token of a second confirmation
    expires_at: datetime | None = None  # and when it expires
    text: str = ""  # outcome of a command executed here


@dataclass(frozen=True, slots=True)
class CommandState:
    status: CommandStatus
    text: str
    expires_at: datetime
    started_at: datetime | None


@dataclass(frozen=True, slots=True)
class OutboxItem:
    id: int
    priority: Priority
    body: str
    created_at: datetime


# ====================================================================== panel


class Panel:
    """The bot's reads and writes. Rows are selected by mode: each mode has one venue."""

    def __init__(self, *, db: Database, settings: Settings, clock: Clock) -> None:
        self.db = db
        self.settings = settings
        self.clock = clock
        self.tz = ZoneInfo(settings.report_timezone)

    # ------------------------------------------------------------------ reading

    def mode(self) -> Mode:
        with self.db.transaction() as s:
            return system_state(s).mode

    def blocks(self) -> Blocks:
        with self.db.transaction() as s:
            return self._blocks(s)

    def _blocks(self, s: Session) -> Blocks:
        state = system_state(s)
        now = self.clock.now()
        halted = state.halted_until is not None and now < state.halted_until
        return Blocks(
            paused=state.paused,
            paused_at=state.paused_at if state.paused else None,
            halted_until=state.halted_until if halted else None,
            halt_reason=state.halt_reason if halted else None,
            locked=state.locked,
            lock_reason=state.lock_reason if state.locked else None,
        )

    def status(self) -> StatusView:
        now = self.clock.now()
        with self.db.transaction() as s:
            mode = system_state(s).mode
            beats = s.scalars(select(Heartbeat).order_by(Heartbeat.component)).all()
            engine = next((b.details for b in beats if b.component == "engine"), {}) or {}
            snapshot = self._last_snapshot(s, mode)
            positions, orders = admin.open_items(s, mode)
            return StatusView(
                mode=mode,
                blocks=self._blocks(s),
                processes=tuple(
                    ProcessView(b.component, b.status, int((now - b.last_beat_at).total_seconds()))
                    for b in beats
                ),
                engine=dict(engine) if engine.get("mode") == mode.value else {},
                equity=None if snapshot is None else snapshot.equity,
                equity_at=None if snapshot is None else snapshot.ts,
                drawdown_pct=None if snapshot is None else snapshot.drawdown_pct,
                positions=positions,
                open_orders=orders,
            )

    def balance(self) -> BalanceView:
        with self.db.transaction() as s:
            mode = system_state(s).mode
            capital = admin._capital_view(s, mode)
            snapshot = self._last_snapshot(s, mode)
            engine = s.get(Heartbeat, "engine")
            details = engine.details if engine is not None else {}
        balances: dict[str, tuple[Decimal, Decimal]] = {}
        balances_at = None
        if details.get("mode") == mode.value and isinstance(details.get("balances"), dict):
            for asset, entry in details["balances"].items():
                balances[asset] = (Decimal(entry["free"]), Decimal(entry["locked"]))
            raw_at = details.get("balances_at")
            balances_at = datetime.fromisoformat(raw_at) if isinstance(raw_at, str) else None
        return BalanceView(
            mode=mode,
            capital=capital,
            equity=None if snapshot is None else snapshot.equity,
            equity_at=None if snapshot is None else snapshot.ts,
            balances=balances,
            balances_at=balances_at,
        )

    def positions(self) -> tuple[Mode, list[PositionView]]:
        with self.db.transaction() as s:
            mode = system_state(s).mode
            query = (
                select(Position)
                .where(Position.mode == mode)
                .where(Position.status.in_(HELD_STATUSES))
                .order_by(Position.id)
            )
            return mode, [
                PositionView(
                    id=p.id,
                    symbol=p.symbol,
                    strategy=p.strategy,
                    status=p.status,
                    quantity=p.quantity,
                    avg_entry_price=p.avg_entry_price,
                    cost_basis=p.cost_basis_quote,
                    stop_loss=p.stop_loss,
                    take_profit=p.take_profit,
                    trailing_stop_pct=p.trailing_stop_pct,
                )
                for p in s.scalars(query)
            ]

    def orders(self) -> tuple[Mode, list[OrderView]]:
        with self.db.transaction() as s:
            mode = system_state(s).mode
            rows = s.scalars(
                select(Order)
                .where(Order.mode == mode)
                .where(Order.status.in_(admin.OPEN_ORDER_STATUSES))
                .order_by(Order.id)
            )
            return mode, [_order_view(o) for o in rows]

    def order(self, order_id: int) -> tuple[Mode, OrderView | None]:
        """An order of the bot in the current mode, whatever its status."""
        with self.db.transaction() as s:
            mode = system_state(s).mode
            order = s.get(Order, order_id)
            if order is None or order.mode is not mode:
                return mode, None
            return mode, _order_view(order)

    def open_items(self) -> tuple[Mode, int, int]:
        """The mode, and the positions and orders open in it: they block a mode change."""
        with self.db.transaction() as s:
            mode = system_state(s).mode
            positions, orders = admin.open_items(s, mode)
            return mode, positions, orders

    def pnl(self, period: str) -> PnlView:
        """Realized PnL and equity change since the start of today, the week or the month."""
        now = self.clock.now()
        local = now.astimezone(self.tz)
        day = datetime.combine(local.date(), time(), tzinfo=self.tz)
        if period == "settimana":
            day -= timedelta(days=local.weekday())
        elif period == "mese":
            day = day.replace(day=1)
        return self._pnl(period, day.astimezone(UTC), now)

    def last_24h(self) -> PnlView:
        now = self.clock.now()
        return self._pnl("24h", now - timedelta(hours=24), now)

    def _pnl(self, period: str, since: datetime, now: datetime) -> PnlView:
        with self.db.transaction() as s:
            mode = system_state(s).mode
            results = list(
                s.scalars(
                    select(Position.realized_pnl)
                    .where(Position.mode == mode)
                    .where(Position.status == PositionStatus.CLOSED)
                    .where(Position.closed_at >= since, Position.closed_at <= now)
                    # positions never filled (entry not executed) are not trades
                    .where(Position.opened_at.is_not(None))
                )
            )
            last = self._last_snapshot(s, mode)
            base = (
                s.scalars(
                    select(EquitySnapshot)
                    .where(EquitySnapshot.mode == mode, EquitySnapshot.ts <= since)
                    .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
                    .limit(1)
                ).first()
                or s.scalars(
                    select(EquitySnapshot)
                    .where(EquitySnapshot.mode == mode, EquitySnapshot.ts > since)
                    .order_by(EquitySnapshot.ts, EquitySnapshot.id)
                    .limit(1)
                ).first()
            )
            change = change_pct = None
            if last is not None and base is not None and last.id != base.id:
                start = base.equity + capital_flows(s, mode, base.ts, last.ts)
                change = last.equity - start
                change_pct = None if start <= 0 else change * HUNDRED / start
        return PnlView(
            mode=mode,
            period=period,
            since=since,
            realized=sum(results, ZERO),
            trades=len(results),
            wins=sum(1 for r in results if r > 0),
            losses=sum(1 for r in results if r < 0),
            equity=None if last is None else last.equity,
            change=change,
            change_pct=change_pct,
        )

    def _last_snapshot(self, s: Session, mode: Mode) -> EquitySnapshot | None:
        return s.scalars(
            select(EquitySnapshot)
            .where(EquitySnapshot.mode == mode)
            .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
            .limit(1)
        ).first()

    # ------------------------------------------------------------------ pause

    def pause(self, actor: str) -> datetime | None:
        """Stop new entries now. Returns when it was paused already, None if paused now."""
        now = self.clock.now()
        with self.db.transaction() as s:
            state = system_state(s, for_update=True)
            if state.paused:
                return state.paused_at or now
            state.paused = True
            state.paused_at = now
            state.paused_by = actor
            state.updated_by = actor
            record_event(s, actor=actor, event_type="paused", mode=state.mode, ts=now)
        return None

    # ------------------------------------------------------------------ commands

    def request(
        self,
        *,
        user_id: int,
        chat_id: int,
        name: CommandName,
        args: dict[str, Any] | None = None,
        confirmations: int = 1,
    ) -> Pending:
        """A command waiting for ``confirmations`` taps of its buttons."""
        now = self.clock.now()
        token = _token()
        expires_at = now + timedelta(seconds=CONFIRM_SECONDS)
        payload = dict(args or {})
        if confirmations == 2:
            payload["confirmations"] = 2
        with self.db.transaction() as s:
            command = Command(
                created_at=now,
                user_id=user_id,
                chat_id=chat_id,
                name=name.value,
                args=payload,
                status=CommandStatus.PENDING_CONFIRMATION,
                requires_confirmation=True,
                confirmation_token=token,
                expires_at=expires_at,
            )
            s.add(command)
            s.flush()
            return Pending(command.id, token, expires_at)

    def confirm(self, token: str, user_id: int) -> Confirmed:
        now = self.clock.now()
        with self.db.transaction() as s:
            command = s.scalars(select(Command).where(Command.confirmation_token == token)).first()
            if command is None:
                return Confirmed(Step.UNKNOWN)
            command_id, name, args = command.id, command.name, dict(command.args or {})
            if command.user_id != user_id:
                return Confirmed(Step.NOT_YOURS, command_id, name, args)
            if command.status is not CommandStatus.PENDING_CONFIRMATION:
                return Confirmed(Step.USED, command_id, name, args)
            if command.expires_at <= now:
                self._expire(s, command_id, CommandStatus.PENDING_CONFIRMATION)
                return Confirmed(Step.EXPIRED, command_id, name, args)
            pending = (Command.id == command_id, Command.confirmation_token == token)
            waiting = Command.status == CommandStatus.PENDING_CONFIRMATION
            if args.get("confirmations") == 2 and command.confirmed_at is None:
                new_token = _token()
                changed = rows_updated(
                    s,
                    update(Command)
                    .where(*pending, waiting)
                    .values(
                        confirmed_at=now,
                        confirmation_token=new_token,
                        expires_at=now + timedelta(seconds=CONFIRM_SECONDS),
                    ),
                )
                if not changed:
                    return Confirmed(Step.USED, command_id, name, args)
                return Confirmed(
                    Step.SECOND,
                    command_id,
                    name,
                    args,
                    token=new_token,
                    expires_at=now + timedelta(seconds=CONFIRM_SECONDS),
                )
            engine = name in ENGINE_COMMANDS
            changed = rows_updated(
                s,
                update(Command)
                .where(*pending, waiting)
                .values(
                    confirmed_at=now,
                    status=CommandStatus.QUEUED if engine else CommandStatus.EXECUTING,
                    started_at=None if engine else now,
                    expires_at=now + timedelta(seconds=QUEUE_SECONDS),
                ),
            )
            if not changed:
                return Confirmed(Step.USED, command_id, name, args)
            if engine:
                return Confirmed(Step.QUEUED, command_id, name, args)
            ok, text = self._execute_here(s, command_id, CommandName(name), args, user_id)
            return Confirmed(Step.DONE if ok else Step.FAILED, command_id, name, args, text=text)

    def cancel(self, token: str, user_id: int) -> bool:
        with self.db.transaction() as s:
            return (
                rows_updated(
                    s,
                    update(Command)
                    .where(Command.confirmation_token == token, Command.user_id == user_id)
                    .where(Command.status == CommandStatus.PENDING_CONFIRMATION)
                    .values(status=CommandStatus.CANCELLED, finished_at=self.clock.now()),
                )
                == 1
            )

    def expire_pending(self, command_id: int) -> bool:
        """Expire a confirmation nobody tapped. False if it was used meanwhile."""
        with self.db.transaction() as s:
            return self._expire(s, command_id, CommandStatus.PENDING_CONFIRMATION)

    def queue(
        self, *, user_id: int, chat_id: int, name: CommandName, args: dict[str, Any] | None = None
    ) -> int:
        """A command for the engine that needs no confirmation."""
        if name not in ENGINE_COMMANDS:
            raise ValueError(f"{name} is not executed by the engine")
        now = self.clock.now()
        with self.db.transaction() as s:
            command = Command(
                created_at=now,
                user_id=user_id,
                chat_id=chat_id,
                name=name.value,
                args=dict(args or {}),
                status=CommandStatus.QUEUED,
                expires_at=now + timedelta(seconds=QUEUE_SECONDS),
            )
            s.add(command)
            s.flush()
            return command.id

    def state(self, command_id: int) -> CommandState:
        with self.db.transaction() as s:
            command = s.get_one(Command, command_id)
            result = command.result or {}
            return CommandState(
                command.status,
                str(result.get("text") or command.error or ""),
                command.expires_at,
                command.started_at,
            )

    def expire_queued(self, command_id: int) -> bool:
        """Expire an engine command not taken in time. False if the engine took it."""
        with self.db.transaction() as s:
            return self._expire(s, command_id, CommandStatus.QUEUED)

    def _expire(self, s: Session, command_id: int, status: CommandStatus) -> bool:
        now = self.clock.now()
        return (
            rows_updated(
                s,
                update(Command)
                .where(Command.id == command_id, Command.status == status)
                .where(Command.expires_at <= now)
                .values(status=CommandStatus.EXPIRED, finished_at=now),
            )
            == 1
        )

    def _execute_here(
        self, s: Session, command_id: int, name: CommandName, args: dict[str, Any], user_id: int
    ) -> tuple[bool, str]:
        """A confirmed command the bot carries out itself, in the confirming transaction."""
        actor = f"telegram:{user_id}"
        now = self.clock.now()
        ok, text = True, ""
        if name is CommandName.UNPAUSE:
            state = system_state(s, for_update=True)
            state.paused = False
            state.updated_by = actor
            record_event(s, actor=actor, event_type="unpaused", mode=state.mode, ts=now)
            text = texts.unpaused(self._blocks(s))
        elif name is CommandName.RISK:
            key, value = str(args.get("key")), str(args.get("value"))
            try:
                before = getattr(self._limits(s), key)
                after = getattr(set_limit(s, self.settings, key, value, actor=actor), key)
            except ValueError:
                ok, text = False, self.limit_invalid(key)
            else:
                record_event(
                    s,
                    actor=actor,
                    event_type="risk_limit_changed",
                    data={"key": key, "from": before, "to": after},
                    ts=now,
                )
                text = texts.limit_changed(key, before, after)
        elif name is CommandName.STRATEGY_ON:
            strategy = str(args.get("strategy"))
            try:
                set_strategy_enabled(s, self.settings, strategy, True, actor=actor)
            except ValueError:
                ok, text = False, texts.strategy_unknown(strategy)
            else:
                record_event(
                    s, actor=actor, event_type="strategy_on", data={"strategy": strategy}, ts=now
                )
                text = texts.strategy_switched(strategy, enabled=True)
        else:
            raise ValueError(f"{name} is not executed by the bot")
        command = s.get_one(Command, command_id)
        command.status = CommandStatus.DONE if ok else CommandStatus.FAILED
        command.finished_at = now
        command.result = {"text": text}
        command.error = None if ok else text[:500]
        return ok, text

    # ------------------------------------------------------------------ strategies and risk

    def strategies(self) -> list[StrategyView]:
        with self.db.transaction() as s:
            return [
                StrategyView(
                    name,
                    enabled=strategy_enabled(s, self.settings, name),
                    changed=strategy_enabled(s, self.settings, name) != configured.enabled,
                )
                for name, configured in sorted(self.settings.strategies.items())
            ]

    def switch_off(self, name: str, actor: str) -> None:
        with self.db.transaction() as s:
            set_strategy_enabled(s, self.settings, name, False, actor=actor)
            record_event(
                s,
                actor=actor,
                event_type="strategy_off",
                data={"strategy": name},
                ts=self.clock.now(),
            )

    def limits(self) -> list[LimitView]:
        with self.db.transaction() as s:
            current = self._limits(s)
        return [
            LimitView(
                key,
                getattr(current, key),
                getattr(self.settings.risk_limits, key),
                getattr(self.settings.risk_hard_caps, key),
            )
            for key in ADJUSTABLE_LIMITS
        ]

    def limit_invalid(self, key: str) -> str:
        cap = getattr(self.settings.risk_hard_caps, key)
        return texts.limit_invalid(key, cap, integer=isinstance(cap, int))

    def check_limit(self, key: str, value: str) -> tuple[Decimal | int, Decimal | int]:
        """The value in force and the one ``value`` would give. Raises ``ValueError``."""
        with self.db.transaction() as s:
            overrides = limit_overrides(s)
        current, _ = effective_limits(self.settings, overrides)
        candidate, ignored = effective_limits(self.settings, {**overrides, key: value})
        rejected = [reason for reason in ignored if reason.startswith(f"{key}:")]
        if rejected:
            raise ValueError(rejected[0])
        return getattr(current, key), getattr(candidate, key)

    def _limits(self, s: Session) -> RiskLimits:
        limits, _ = effective_limits(self.settings, limit_overrides(s))
        return limits

    # ------------------------------------------------------------------ process

    def beat(self, started_at: datetime, users: int) -> None:
        with self.db.transaction() as s:
            beat(
                s,
                COMPONENT,
                status="running",
                started_at=started_at,
                now=self.clock.now(),
                details={"users": users},
            )

    def stopped(self, started_at: datetime) -> None:
        with self.db.transaction() as s:
            beat(s, COMPONENT, status="stopped", started_at=started_at, now=self.clock.now())

    def outbox(self) -> list[OutboxItem]:
        with self.db.transaction() as s:
            rows = s.scalars(
                select(Notification)
                .where(Notification.status == NotificationStatus.PENDING)
                .order_by(Notification.created_at, Notification.id)
                .limit(OUTBOX_BATCH)
            )
            return [OutboxItem(n.id, n.priority, n.body, n.created_at) for n in rows]

    def delivered(self, ids: list[int]) -> None:
        now = self.clock.now()
        with self.db.transaction() as s:
            for notification in s.scalars(select(Notification).where(Notification.id.in_(ids))):
                notification.status = NotificationStatus.SENT
                notification.sent_at = now
                notification.attempts += 1

    def not_delivered(self, ids: list[int], error: str, *, permanent: bool) -> None:
        with self.db.transaction() as s:
            for notification in s.scalars(select(Notification).where(Notification.id.in_(ids))):
                notification.attempts += 1
                notification.last_error = error[:500]
                if permanent:
                    notification.status = NotificationStatus.FAILED

    def report_due(self, at: time) -> bool:
        """True from ``at`` (local time) until today's report is queued."""
        now = self.clock.now()
        local = now.astimezone(self.tz)
        due = datetime.combine(local.date(), at, tzinfo=self.tz).astimezone(UTC)
        if now < due:
            return False
        with self.db.transaction() as s:
            sent = s.scalar(
                select(func.count())
                .select_from(Notification)
                .where(Notification.kind == DAILY_REPORT_KIND)
                .where(Notification.created_at >= due)
            )
        return not sent

    def queue_report(self, body: str) -> None:
        with self.db.transaction() as s:
            notify(
                s, priority=Priority.INFO, kind=DAILY_REPORT_KIND, body=body, now=self.clock.now()
            )


def _order_view(order: Order) -> OrderView:
    return OrderView(
        id=order.id,
        symbol=order.symbol,
        role=order.role.value,
        side=order.side.value,
        order_type=order.order_type.value,
        quantity=order.quantity,
        filled=order.filled_quantity,
        price=order.price,
        stop_price=order.stop_price,
        status=order.status.value,
    )


def _token() -> str:
    return secrets.token_urlsafe(16)[:22]  # 128 bits of randomness, fits the column (32)
