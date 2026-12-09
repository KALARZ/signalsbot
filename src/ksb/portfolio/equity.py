"""Equity, open risk and loss limits. Shared by the engine and the guardian.

Equity of the bot = allocated capital (``capital_events``) + realized PnL +
unrealized PnL of its positions, valued at the bid minus the exit commission
(what a sale would bring now). Other assets on the account are ignored.

Loss limits compare the equity with the equity 24 hours / 7 days earlier,
adjusted for deposits and withdrawals in between. Drawdown is measured from a
high-water mark that moves with deposits and withdrawals, so they never count
as profit or loss.

The drawdown limit is also crossed when the bot holds no position and has less
room above its floor than half the risk of a trade: from there it could only
open ever smaller positions until none passes, a stop nobody would be told
about. It locks instead, as at the floor, and the backtester simulates the same
rule (``research.backtest.STUCK_SHARE``).

A manual resume (/resume) restarts from the current equity every limit still
crossed at that moment, or it would trip again at the next check: it writes a
snapshot whose ``source`` is ``reset:`` followed by the limits restarted (``d``
24 hours, ``w`` 7 days, ``p`` the peak of the drawdown). Until 24 hours / 7 days
have passed, that snapshot is the reference of the restarted window; the peak
restarts from its equity. Limits that were not crossed keep counting.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.config.settings import RiskLimits
from ksb.core.enums import Mode, PositionStatus
from ksb.core.numbers import derived
from ksb.db.models import CapitalEvent, EquitySnapshot, Position
from ksb.db.session import system_state
from ksb.execution.adapters.base import Quote
from ksb.observability.messages import num

ZERO = Decimal(0)
HUNDRED = Decimal(100)
DAY = timedelta(hours=24)
WEEK = timedelta(days=7)
#: With no position held and less room above the drawdown floor than this share of
#: the risk per trade, the drawdown limit counts as crossed (see the docstring).
STUCK_SHARE = Decimal("0.5")
HELD_STATUSES = (
    PositionStatus.OPENING,
    PositionStatus.OPEN,
    PositionStatus.CLOSING,
    PositionStatus.NEEDS_ATTENTION,
)


class MissingPrice(Exception):
    """A held position has no price: equity cannot be computed (fail closed)."""


@dataclass(frozen=True, slots=True)
class PositionMark:
    position_id: int
    symbol: str
    base: str
    strategy: str
    quantity: Decimal
    cost_basis: Decimal
    stop_loss: Decimal | None
    value: Decimal  # liquidation value: bid minus exit commission
    unrealized: Decimal
    risk_to_stop: Decimal  # loss from now if the stop executes (slippage and fees included)


@dataclass(frozen=True, slots=True)
class Valuation:
    allocated_capital: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    positions_value: Decimal
    open_cost_basis: Decimal
    open_risk: Decimal
    marks: tuple[PositionMark, ...]
    held: int  # positions held, including entries not filled yet

    @property
    def equity(self) -> Decimal:
        return self.allocated_capital + self.realized_pnl + self.unrealized_pnl

    @property
    def cash(self) -> Decimal:
        """Quote currency the bot owns and has not invested."""
        return self.allocated_capital + self.realized_pnl - self.open_cost_basis

    def exposure(self, base: str) -> Decimal:
        return sum((m.value for m in self.marks if m.base == base), ZERO)


def allocated_capital(session: Session, mode: Mode) -> Decimal:
    # Summed in Python: exact on both databases (SQLite stores decimals as text).
    amounts = session.scalars(select(CapitalEvent.amount).where(CapitalEvent.mode == mode))
    return sum(amounts, ZERO)


def realized_pnl(session: Session, mode: Mode, venue: str) -> Decimal:
    amounts = session.scalars(
        select(Position.realized_pnl).where(Position.mode == mode).where(Position.venue == venue)
    )
    return sum(amounts, ZERO)


def book_cash(session: Session, mode: Mode, venue: str) -> Decimal:
    """Quote currency the bot owns and has not invested, from its books alone (no prices).

    The same as ``Valuation.cash``.
    """
    invested = session.scalars(
        select(Position.cost_basis_quote)
        .where(Position.mode == mode)
        .where(Position.venue == venue)
        .where(Position.status.in_(HELD_STATUSES))
        .where(Position.quantity > 0)
    )
    owned = allocated_capital(session, mode) + realized_pnl(session, mode, venue)
    return owned - sum(invested, ZERO)


def capital_flows(session: Session, mode: Mode, after: datetime, until: datetime) -> Decimal:
    amounts = session.scalars(
        select(CapitalEvent.amount)
        .where(CapitalEvent.mode == mode)
        .where(CapitalEvent.ts > after)
        .where(CapitalEvent.ts <= until)
    )
    return sum(amounts, ZERO)


def value_portfolio(
    session: Session,
    mode: Mode,
    quotes: Mapping[str, Quote],
    *,
    fee_rate: Decimal,
    stop_slippage: Decimal,
    venue: str,
) -> Valuation:
    """Value the positions of the bot. Fee rate and stop slippage are fractions (0.001 = 0.1%)."""
    held = session.scalars(
        select(Position)
        .where(Position.mode == mode)
        .where(Position.venue == venue)
        .where(Position.status.in_(HELD_STATUSES))
        .order_by(Position.id)
    ).all()
    marks: list[PositionMark] = []
    for position in held:
        if position.quantity <= 0:
            continue
        quote = quotes.get(position.symbol)
        if quote is None:
            raise MissingPrice(position.symbol)
        value = position.quantity * quote.bid * (1 - fee_rate)
        if position.stop_loss is None or position.status is PositionStatus.NEEDS_ATTENTION:
            risk = value
        else:
            at_stop = position.quantity * position.stop_loss * (1 - stop_slippage) * (1 - fee_rate)
            risk = max(ZERO, value - at_stop)
        marks.append(
            PositionMark(
                position_id=position.id,
                symbol=position.symbol,
                base=position.symbol.split("/")[0],
                strategy=position.strategy,
                quantity=position.quantity,
                cost_basis=position.cost_basis_quote,
                stop_loss=position.stop_loss,
                value=value,
                unrealized=value - position.cost_basis_quote,
                risk_to_stop=risk,
            )
        )
    return Valuation(
        allocated_capital=allocated_capital(session, mode),
        realized_pnl=realized_pnl(session, mode, venue),
        unrealized_pnl=sum((m.unrealized for m in marks), ZERO),
        positions_value=sum((m.value for m in marks), ZERO),
        open_cost_basis=sum((m.cost_basis for m in marks), ZERO),
        open_risk=sum((m.risk_to_stop for m in marks), ZERO),
        marks=tuple(marks),
        held=len(held),
    )


@dataclass(frozen=True, slots=True)
class LossCheck:
    equity: Decimal
    open_risk: Decimal
    loss_24h: Decimal
    limit_24h: Decimal
    loss_7d: Decimal
    limit_7d: Decimal
    high_water_mark: Decimal
    drawdown_pct: Decimal
    drawdown_floor: Decimal
    breaches: tuple[str, ...]
    near_floor: bool  # the drawdown limit is crossed by the rule of STUCK_SHARE

    @property
    def budgets(self) -> dict[str, Decimal]:
        """Loss still allowed by each limit after every open position hits its stop."""
        return {
            "daily": self.limit_24h - self.loss_24h - self.open_risk,
            "weekly": self.limit_7d - self.loss_7d - self.open_risk,
            "drawdown": self.equity - self.drawdown_floor - self.open_risk,
        }


RESET_SOURCE = "reset:"
RESET_DAILY, RESET_WEEKLY, RESET_PEAK = "d", "w", "p"


def _latest_reset(
    session: Session, mode: Mode, after: datetime, until: datetime, flag: str
) -> EquitySnapshot | None:
    """The latest reset of ``flag`` in (``after``, ``until``]. Resets are rare: read them all."""
    resets = session.scalars(
        select(EquitySnapshot)
        .where(EquitySnapshot.mode == mode)
        .where(EquitySnapshot.source.startswith(RESET_SOURCE))
        .where(EquitySnapshot.ts > after, EquitySnapshot.ts <= until)
        .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
    )
    for snapshot in resets:
        if flag in snapshot.source[len(RESET_SOURCE) :]:
            return snapshot
    return None


def _reference(
    session: Session, mode: Mode, now: datetime, span: timedelta, flag: str
) -> tuple[Decimal, datetime] | None:
    at = now - span
    reset = _latest_reset(session, mode, at, now, flag)
    if reset is not None:  # restarted by /resume within the window
        return reset.equity, reset.ts
    before = session.scalars(
        select(EquitySnapshot)
        .where(EquitySnapshot.mode == mode)
        .where(EquitySnapshot.ts <= at)
        .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
        .limit(1)
    ).first()
    if before is None:
        before = session.scalars(
            select(EquitySnapshot)
            .where(EquitySnapshot.mode == mode)
            .order_by(EquitySnapshot.ts, EquitySnapshot.id)
            .limit(1)
        ).first()
    return None if before is None else (before.equity, before.ts)


def _window_loss(
    session: Session,
    mode: Mode,
    now: datetime,
    span: timedelta,
    flag: str,
    equity: Decimal,
    pct: Decimal,
) -> tuple[Decimal, Decimal]:
    reference = _reference(session, mode, now, span, flag)
    if reference is None:
        return ZERO, equity * pct / HUNDRED
    ref_equity, ref_ts = reference
    base = ref_equity + capital_flows(session, mode, ref_ts, now)
    return base - equity, base * pct / HUNDRED


def high_water_mark(session: Session, mode: Mode, now: datetime, equity: Decimal) -> Decimal:
    last = session.scalars(
        select(EquitySnapshot)
        .where(EquitySnapshot.mode == mode)
        .order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc())
        .limit(1)
    ).first()
    if last is None:
        return equity
    moved = last.high_water_mark + capital_flows(session, mode, last.ts, now)
    return max(moved, equity)


def check_losses(
    session: Session,
    mode: Mode,
    now: datetime,
    valuation: Valuation,
    limits: RiskLimits,
) -> LossCheck:
    equity = valuation.equity
    loss_24h, limit_24h = _window_loss(
        session, mode, now, DAY, RESET_DAILY, equity, limits.daily_loss_limit_pct
    )
    loss_7d, limit_7d = _window_loss(
        session, mode, now, WEEK, RESET_WEEKLY, equity, limits.weekly_loss_limit_pct
    )
    hwm = high_water_mark(session, mode, now, equity)
    drawdown = ZERO if hwm <= 0 else derived((hwm - equity) * HUNDRED / hwm)
    floor = hwm * (1 - limits.max_drawdown_pct / HUNDRED)
    trade_risk = equity * limits.risk_per_trade_pct / HUNDRED
    near_floor = (
        drawdown < limits.max_drawdown_pct
        and valuation.held == 0
        and equity - floor < trade_risk * STUCK_SHARE
    )
    breaches: list[str] = []
    if limit_24h > 0 and loss_24h >= limit_24h:
        breaches.append("daily")
    if limit_7d > 0 and loss_7d >= limit_7d:
        breaches.append("weekly")
    if drawdown >= limits.max_drawdown_pct or near_floor:
        breaches.append("drawdown")
    return LossCheck(
        equity=equity,
        open_risk=valuation.open_risk,
        loss_24h=loss_24h,
        limit_24h=limit_24h,
        loss_7d=loss_7d,
        limit_7d=limit_7d,
        high_water_mark=hwm,
        drawdown_pct=drawdown,
        drawdown_floor=floor,
        breaches=tuple(breaches),
        near_floor=near_floor,
    )


def write_snapshot(
    session: Session,
    mode: Mode,
    now: datetime,
    valuation: Valuation,
    check: LossCheck,
    *,
    source: str,
) -> EquitySnapshot:
    # Products of prices, quantities and fee factors can carry more decimals than the
    # column holds (18): store them rounded like every other computed value.
    snapshot = EquitySnapshot(
        mode=mode,
        ts=now,
        source=source,
        equity=derived(valuation.equity),
        cash=derived(valuation.cash),
        positions_value=derived(valuation.positions_value),
        unrealized_pnl=derived(valuation.unrealized_pnl),
        realized_pnl_total=derived(valuation.realized_pnl),
        high_water_mark=derived(check.high_water_mark),
        drawdown_pct=check.drawdown_pct,
    )
    session.add(snapshot)
    return snapshot


def write_reset(
    session: Session,
    mode: Mode,
    now: datetime,
    valuation: Valuation,
    check: LossCheck,
    *,
    flags: str,
) -> EquitySnapshot:
    """The snapshot of a manual resume: the limits in ``flags`` restart from this equity."""
    if not flags or set(flags) - {RESET_DAILY, RESET_WEEKLY, RESET_PEAK}:
        raise ValueError(f"invalid reset flags: {flags!r}")
    hwm = valuation.equity if RESET_PEAK in flags else check.high_water_mark
    drawdown = ZERO if hwm <= 0 else derived((hwm - valuation.equity) * HUNDRED / hwm)
    snapshot = EquitySnapshot(
        mode=mode,
        ts=now,
        source=RESET_SOURCE + flags,
        equity=derived(valuation.equity),
        cash=derived(valuation.cash),
        positions_value=derived(valuation.positions_value),
        unrealized_pnl=derived(valuation.unrealized_pnl),
        realized_pnl_total=derived(valuation.realized_pnl),
        high_water_mark=derived(hwm),
        drawdown_pct=max(drawdown, ZERO),
    )
    session.add(snapshot)
    return snapshot


@dataclass(frozen=True, slots=True)
class AppliedHalt:
    kind: str  # "daily" | "weekly" | "drawdown" | "drawdown_near_floor"
    loss_pct: Decimal
    until: datetime | None


def apply_breaches(
    session: Session, now: datetime, check: LossCheck, *, actor: str
) -> list[AppliedHalt]:
    """Turn breaches into blocks on the system state. Returns the blocks newly applied.

    A block in force is never extended by the same breach being seen again, so
    the 24-hour halt really ends after 24 hours.
    """
    state = system_state(session, for_update=True)
    applied: list[AppliedHalt] = []
    if "drawdown" in check.breaches and not state.locked:
        state.locked = True
        state.locked_at = now
        state.lock_reason = f"drawdown {num(check.drawdown_pct, 2)}%"
        if check.near_floor:
            state.lock_reason += ", a meno di mezzo trade dal limite"
        state.updated_by = actor
        kind = "drawdown_near_floor" if check.near_floor else "drawdown"
        applied.append(AppliedHalt(kind, check.drawdown_pct, None))
    halted = state.halted_until is not None and now < state.halted_until
    if "weekly" in check.breaches and not (halted and state.halt_reason == "weekly"):
        state.halted_until = max(now + WEEK, state.halted_until or now)
        state.halt_reason = "weekly"
        state.updated_by = actor
        applied.append(
            AppliedHalt("weekly", _pct(check.loss_7d, check.limit_7d, check), state.halted_until)
        )
    elif "daily" in check.breaches and not halted:
        state.halted_until = now + DAY
        state.halt_reason = "daily"
        state.updated_by = actor
        applied.append(
            AppliedHalt("daily", _pct(check.loss_24h, check.limit_24h, check), state.halted_until)
        )
    return applied


def _pct(loss: Decimal, limit: Decimal, check: LossCheck) -> Decimal:
    base = check.equity + loss
    return ZERO if base <= 0 else derived(loss * HUNDRED / base)
