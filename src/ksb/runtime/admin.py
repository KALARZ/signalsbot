"""What the operator can do outside the trading loop: mode, capital, a manual signal, status.

These work on the database only; the CLI adds what needs the exchange (the free
balance checked before a deposit). Messages are in Italian, for the operator.

- The mode changes only with nothing open in the current mode: no position,
  no order in flight or on the book. The caller holds the engine lock, so no
  engine can open something between the check and the change.
- The capital of testnet and live is the part of the account that belongs to
  the bot (the account is not dedicated): deposits and withdrawals record it.
  The bot's cash can never exceed the free balance of the account, and only
  cash that is not invested can be withdrawn. Paper capital comes from the
  settings file; live is refused in this phase.
- A manual signal goes through the same checks as any other (Validator, Risk
  Manager): it is stored as an ``internal`` signal, marked as coming from the CLI.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ksb.core.enums import (
    ACTIVE_ORDER_STATUSES,
    PENDING_ORDER_STATUSES,
    Action,
    CapitalEventKind,
    EntryOrderType,
    Mode,
    SignalStatus,
    Timeframe,
)
from ksb.core.ids import new_ulid
from ksb.core.signal import Signal
from ksb.core.timeutil import Clock
from ksb.db.models import (
    CapitalEvent,
    EquitySnapshot,
    Heartbeat,
    Order,
    Position,
    SignalRecord,
)
from ksb.db.session import Database, system_state
from ksb.ingestion.store import Stored, store_signal
from ksb.observability.audit import record_event
from ksb.observability.messages import num
from ksb.portfolio.equity import HELD_STATUSES, allocated_capital, book_cash, realized_pnl
from ksb.runtime.factory import LIVE_REFUSED, venue_name

OPEN_ORDER_STATUSES = PENDING_ORDER_STATUSES | ACTIVE_ORDER_STATUSES
RECENT_CAPITAL_EVENTS = 10


class Refused(Exception):
    """The operation is not allowed now. The message says why."""


# ====================================================================== mode


def open_items(session: Session, mode: Mode) -> tuple[int, int]:
    """Positions held and orders not finished in ``mode``: they block a mode change."""
    positions = session.scalar(
        select(func.count())
        .select_from(Position)
        .where(Position.mode == mode)
        .where(Position.status.in_(HELD_STATUSES))
    )
    orders = session.scalar(
        select(func.count())
        .select_from(Order)
        .where(Order.mode == mode)
        .where(Order.status.in_(OPEN_ORDER_STATUSES))
    )
    return positions or 0, orders or 0


def switch_mode(db: Database, target: Mode, *, actor: str, clock: Clock) -> Mode:
    """Set the mode to ``target`` and return the previous one. Hold the engine lock."""
    if target is Mode.LIVE:
        raise Refused(LIVE_REFUSED)
    with db.transaction() as s:
        state = system_state(s, for_update=True)
        current = state.mode
        if current is target:
            return current
        positions, orders = open_items(s, current)
        if positions or orders:
            raise Refused(
                f"in modalità {current.value} ci sono ancora {positions} posizioni e "
                f"{orders} ordini aperti: chiudili prima di cambiare modalità"
            )
        state.mode = target
        state.updated_by = actor
        record_event(
            s,
            actor=actor,
            event_type="mode_changed",
            mode=target,
            data={"from": current.value, "to": target.value},
            ts=clock.now(),
        )
    return current


# ====================================================================== capital


@dataclass(frozen=True, slots=True)
class CapitalRow:
    ts: datetime
    kind: CapitalEventKind
    amount: Decimal
    actor: str
    note: str | None


@dataclass(frozen=True, slots=True)
class CapitalView:
    mode: Mode
    allocated: Decimal
    realized: Decimal
    cash: Decimal  # owned and not invested
    recent: tuple[CapitalRow, ...]


def capital_view(db: Database) -> CapitalView:
    with db.transaction() as s:
        mode = system_state(s).mode
        return _capital_view(s, mode)


def _capital_view(s: Session, mode: Mode) -> CapitalView:
    venue = venue_name(mode)
    rows = s.scalars(
        select(CapitalEvent)
        .where(CapitalEvent.mode == mode)
        .order_by(CapitalEvent.ts.desc(), CapitalEvent.id.desc())
        .limit(RECENT_CAPITAL_EVENTS)
    ).all()
    return CapitalView(
        mode=mode,
        allocated=allocated_capital(s, mode),
        realized=realized_pnl(s, mode, venue),
        cash=book_cash(s, mode, venue),
        recent=tuple(CapitalRow(r.ts, r.kind, r.amount, r.actor, r.note) for r in rows),
    )


def check_capital_mode(mode: Mode) -> None:
    if mode is Mode.PAPER:
        raise Refused(
            "in paper il capitale è paper.initial_balance del file di configurazione, "
            "registrato dall'engine al primo avvio"
        )
    if mode is Mode.LIVE:
        raise Refused(LIVE_REFUSED)


def record_capital(
    db: Database,
    *,
    mode: Mode,
    kind: CapitalEventKind,
    amount: Decimal,
    asset: str,
    free_balance: Decimal | None,
    actor: str,
    clock: Clock,
    note: str | None = None,
) -> CapitalView:
    """Record a deposit or a withdrawal of the bot's capital in ``mode``.

    ``free_balance``: the account's free ``asset`` on the exchange, read just
    before; required for a deposit.
    """
    if kind not in (CapitalEventKind.DEPOSIT, CapitalEventKind.WITHDRAWAL):
        raise ValueError(f"not a deposit or a withdrawal: {kind}")
    if not amount.is_finite() or amount <= 0:
        raise Refused("l'importo deve essere maggiore di zero")
    check_capital_mode(mode)
    with db.transaction() as s:
        current = system_state(s).mode
        if current is not mode:
            raise Refused(f"la modalità è cambiata in {current.value}: riprova")
        cash = book_cash(s, mode, venue_name(mode))
        if kind is CapitalEventKind.DEPOSIT:
            if free_balance is None:
                raise ValueError("a deposit needs the account's free balance")
            if cash + amount > free_balance:
                raise Refused(
                    f"sul conto ci sono {num(free_balance)} {asset} liberi: con questo deposito "
                    f"il bot ne considererebbe suoi {num(cash + amount)}"
                )
            signed = amount
        else:
            if amount > cash:
                raise Refused(
                    f"il bot ha {num(cash)} {asset} non investiti: non si può prelevare di più"
                )
            signed = -amount
        now = clock.now()
        s.add(
            CapitalEvent(
                mode=mode, ts=now, kind=kind, amount=signed, asset=asset, actor=actor, note=note
            )
        )
        record_event(
            s,
            actor=actor,
            event_type=f"capital_{kind.value}",
            mode=mode,
            data={"amount": str(signed), "asset": asset},
            ts=now,
        )
        s.flush()
        return _capital_view(s, mode)


# ====================================================================== manual signal


def inject_signal(
    db: Database,
    *,
    strategy: str,
    symbol: str,
    action: Action,
    timeframe: Timeframe,
    clock: Clock,
    order_type: EntryOrderType = EntryOrderType.MARKET,
    price: Decimal | None = None,
    stop_loss: Decimal | None = None,
    take_profit: Decimal | None = None,
    trailing_stop_pct: Decimal | None = None,
) -> Stored:
    try:
        signal = Signal(
            signal_id=f"cli-{new_ulid()}",
            source="internal",
            strategy=strategy,
            symbol=symbol,
            action=action,
            order_type=order_type,
            price=price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            trailing_stop_pct=trailing_stop_pct,
            timeframe=timeframe,
            timestamp=clock.now(),
            metadata={"origin": "cli"},
        )
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in error['loc']) or 'segnale'}: {error['msg']}"
            for error in exc.errors()
        )
        raise Refused(f"segnale non valido: {problems}") from None
    return store_signal(db, signal, clock, raw_payload=signal.model_dump(mode="json"))


def signal_outcome(db: Database, record_id: int) -> tuple[SignalStatus, str | None]:
    """Status of a stored signal and the reason given by the Validator or the Risk Manager."""
    with db.transaction() as s:
        record = s.get_one(SignalRecord, record_id)
        return record.status, record.status_reason


# ====================================================================== status


@dataclass(frozen=True, slots=True)
class ProcessBeat:
    component: str
    status: str
    last_beat_at: datetime


@dataclass(frozen=True, slots=True)
class PositionLine:
    symbol: str
    strategy: str
    status: str
    quantity: Decimal
    avg_entry_price: Decimal | None
    stop_loss: Decimal | None
    take_profit: Decimal | None


@dataclass(frozen=True, slots=True)
class Status:
    mode: Mode
    entries_allowed: bool
    blocks: tuple[str, ...]
    processes: tuple[ProcessBeat, ...]
    capital: CapitalView
    equity: Decimal | None
    equity_at: datetime | None
    drawdown_pct: Decimal | None
    positions: tuple[PositionLine, ...]
    open_orders: int


def status(db: Database, clock: Clock) -> Status:
    now = clock.now()
    with db.transaction() as s:
        state = system_state(s)
        mode = state.mode
        blocks: list[str] = []
        if state.paused:
            blocks.append("pausa")
        if state.halted_until is not None and now < state.halted_until:
            blocks.append(f"kill switch ({state.halt_reason or 'limite di perdita'})")
        if state.locked:
            blocks.append(f"blocco drawdown ({state.lock_reason or 'sblocco manuale'})")
        beats = s.scalars(select(Heartbeat).order_by(Heartbeat.component)).all()
        snapshot = s.scalars(
            select(EquitySnapshot)
            .where(EquitySnapshot.mode == mode)
            .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
            .limit(1)
        ).first()
        positions = s.scalars(
            select(Position)
            .where(Position.mode == mode)
            .where(Position.status.in_(HELD_STATUSES))
            .order_by(Position.id)
        ).all()
        _, orders = open_items(s, mode)
        return Status(
            mode=mode,
            entries_allowed=state.entries_allowed(now),
            blocks=tuple(blocks),
            processes=tuple(ProcessBeat(b.component, b.status, b.last_beat_at) for b in beats),
            capital=_capital_view(s, mode),
            equity=None if snapshot is None else snapshot.equity,
            equity_at=None if snapshot is None else snapshot.ts,
            drawdown_pct=None if snapshot is None else snapshot.drawdown_pct,
            positions=tuple(
                PositionLine(
                    p.symbol,
                    p.strategy,
                    p.status.value,
                    p.quantity,
                    p.avg_entry_price,
                    p.stop_loss,
                    p.take_profit,
                )
                for p in positions
            ),
            open_orders=orders,
        )
