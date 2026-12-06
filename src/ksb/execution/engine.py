"""Execution Engine: the life of a position, from the entry to the last fill.

The engine is the only component that sends orders (through the ``OrderDesk``).
What it guarantees:

- an open position gets an exchange-side stop for the whole quantity held, right
  after the entry; if the stop cannot be placed, the position is sold at market;
- an exit cancels the protection first and puts it back if the sale fails;
- a sale is never repeated while the outcome of the previous one is unknown;
- a position is closed in the books only when every execution has been
  imported, so its realized PnL is exact;
- nothing loops: one call makes a bounded number of attempts; what is left is
  retried by the next poll or reconciliation, with an alert.

Positions are long only (spot). Quantities held are net of commissions paid in
the base asset.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.config.settings import Settings
from ksb.core.enums import (
    TERMINAL_ORDER_STATUSES,
    CloseReason,
    OrderRole,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionStatus,
    Priority,
    TimeInForce,
)
from ksb.core.ids import client_order_id, new_ulid, order_list_id
from ksb.core.numbers import floor_to_step
from ksb.core.timeutil import Clock
from ksb.db.models import Order, Position
from ksb.db.session import Database, system_state
from ksb.execution.adapters.base import ExchangeError, RejectReason, SymbolRules
from ksb.execution.orders import LIVE, UNRESOLVED, OrderDesk, SendOutcome, SendStatus
from ksb.observability import messages
from ksb.observability.audit import notify, record_event
from ksb.observability.logging import get_logger
from ksb.portfolio.accounting import write_off_dust

ZERO = Decimal(0)
HUNDRED = Decimal(100)
PROTECTIVE = (OrderRole.STOP_LOSS, OrderRole.TAKE_PROFIT)
OPEN_ORDER_STATUSES = (OrderStatus.INTENT, *UNRESOLVED, *LIVE)
# Free balance below this share of the quantity held means coins are missing, not rounding.
SHORTFALL_TOLERANCE = Decimal("0.99")
ACTOR = "engine"


class ProtectOutcome(StrEnum):
    PROTECTED = "protected"
    EXITED = "exited"  # no stop possible (or target already reached): the position is being sold
    UNKNOWN = "unknown"  # no stop confirmed yet: alert sent, retried by the next poll
    NOT_OPEN = "not_open"


class CloseOutcome(StrEnum):
    CLOSED = "closed"
    SETTLING = "settling"  # sold; waiting for the exchange to report every execution
    ALREADY_CLOSED = "already_closed"
    BUSY = "busy"  # the entry is still in progress
    NEEDS_ATTENTION = "needs_attention"  # inconsistent state: left to the user
    FAILED = "failed"  # the sale failed: the position is open again, stop put back if possible
    UNKNOWN = "unknown"  # the outcome of the sale is unknown: resolved by the next poll


@dataclass(frozen=True, slots=True)
class _Plan:
    stop_id: int
    take_profit_id: int | None


class ExecutionEngine:
    """Opens, protects, monitors and closes the positions of one mode on one venue."""

    def __init__(self, *, db: Database, desk: OrderDesk, settings: Settings, clock: Clock) -> None:
        self.db = db
        self.desk = desk
        self.adapter = desk.adapter
        self.rules = desk.rules
        self.mode = desk.mode
        self.venue = desk.venue
        self.cfg = settings.execution
        self.quote_asset = settings.quote_asset
        self.fee_rate = settings.sizing.fee_rate_pct / HUNDRED
        self.clock = clock
        self.log = get_logger("execution")

    # ================================================================== entries

    def execute_entry(self, position_id: int) -> None:
        """Send the entry prepared by the Risk Manager, then open and protect the position."""
        with self.db.transaction() as s:
            entry = self._entry_order(s, position_id)
            entry_id = entry.id
            send = entry.status is OrderStatus.INTENT
            if send and not system_state(s).entries_allowed(self.clock.now()):
                self.desk.abandon(entry, "ingressi bloccati")
                send = False
        if send:
            self.desk.send(entry_id)
        self.finish_entry(position_id)

    def finish_entry(self, position_id: int) -> None:
        """Open (and protect) or close a position once the final state of its entry is known."""
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            entry = self._entry_order(s, position_id)
            if position.status is not PositionStatus.OPENING or not self._entry_settled(entry):
                return
            entry_id, filled = entry.id, entry.filled_quantity > 0
        if filled:
            self.desk.sync_fills(entry_id, wait=True)  # best effort: the stop must not wait
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            entry = s.get_one(Order, entry_id)
            if position.status is not PositionStatus.OPENING:
                return
            now = self.clock.now()
            if entry.filled_quantity == 0:
                self._close_books(s, position, CloseReason.NOT_FILLED, announce=False)
                priority, body = self._unfilled_message(position, entry)
                notify(s, priority=priority, kind="entry", body=body, now=now)
                return
            position.status = PositionStatus.OPEN
            position.opened_at = now
            position.trail_high = entry.avg_fill_price
            notify(
                s,
                priority=Priority.INFO,
                kind="entry",
                body=messages.entry_opened(
                    self.mode,
                    position.symbol,
                    position.strategy,
                    self._held_quantity(s, position),
                    entry.avg_fill_price or ZERO,
                    position.stop_loss or ZERO,
                    position.take_profit,
                    position.risk_amount or ZERO,
                    self.quote_asset,
                ),
                now=now,
            )
            self._event(s, "position_opened", position, {"entry": entry.client_order_id})
        self.protect(position_id)

    def _entry_settled(self, entry: Order) -> bool:
        """True when the entry's final state is known.

        An entry declared ``not_found`` keeps its slot for a while: if it shows up
        late (filled), it is managed as a normal position instead of being orphaned.
        """
        if entry.status not in TERMINAL_ORDER_STATUSES:
            return False
        if entry.status is OrderStatus.NOT_FOUND and entry.submitted_at is not None:
            watch = timedelta(minutes=self.cfg.not_found_watch_minutes)
            return self.clock.now() >= entry.submitted_at + watch
        return True

    def _unfilled_message(self, position: Position, entry: Order) -> tuple[Priority, str]:
        symbol, strategy = position.symbol, position.strategy
        if entry.status is OrderStatus.REJECTED:
            reason = messages.reject_reason((entry.last_error or "").split(":", 1)[0])
            return Priority.WARNING, messages.order_rejected(self.mode, symbol, "Ingresso", reason)
        if entry.status is OrderStatus.NOT_FOUND:
            detail = "non è mai arrivato all'exchange e non viene reinviato"
            return Priority.WARNING, messages.order_rejected(self.mode, symbol, "Ingresso", detail)
        if entry.status is OrderStatus.CANCELED:
            detail = entry.last_error or "annullato"
            return Priority.INFO, messages.entry_cancelled(self.mode, symbol, strategy, detail)
        return Priority.INFO, messages.entry_not_filled(self.mode, symbol, strategy)

    # ================================================================== protection

    def protect(self, position_id: int, *, allow_exit: bool = True) -> ProtectOutcome:
        """Make sure an open position has a live stop on the exchange for the quantity held.

        A few attempts, then either an exit at market (``allow_exit``) or an alert,
        leaving the retry to the next poll. It never calls itself back.
        """
        cap: Decimal | None = None
        for _attempt in range(self.cfg.protection_attempts + 1):
            with self.db.transaction() as s:
                position = s.get_one(Position, position_id)
                if position.status is not PositionStatus.OPEN:
                    return ProtectOutcome.NOT_OPEN
                pending = self._orders(s, position_id, PROTECTIVE, OPEN_ORDER_STATUSES)
                for order in pending:
                    if order.status is OrderStatus.INTENT:
                        self.desk.abandon(order, "never sent")
                unresolved = [o.id for o in pending if o.status in UNRESOLVED]
                live = [o.id for o in pending if o.status in LIVE]
            if self.is_protected(position_id):
                return ProtectOutcome.PROTECTED
            if unresolved:
                for order_id in unresolved:
                    self.desk.resolve(order_id)
                with self.db.transaction() as s:
                    if self._orders(s, position_id, PROTECTIVE, UNRESOLVED):
                        self._alert_unprotected(s, position_id, "esito dello stop sconosciuto")
                        return ProtectOutcome.UNKNOWN
                continue
            if live:
                # A stop that no longer covers the quantity (e.g. after a partial take
                # profit, whose OCO stop leg expires): replace it.
                if not self.desk.cancel(live):
                    with self.db.transaction() as s:
                        self._alert_unprotected(
                            s, position_id, "stop da sostituire, non cancellabile"
                        )
                    return ProtectOutcome.UNKNOWN
                continue
            plan = self._plan_protection(position_id, cap)
            if plan is None:
                return self._dispose_remainder(position_id, allow_exit=allow_exit)
            outcome = self._send_protection(plan)
            if outcome.status is SendStatus.PLACED:
                with self.db.transaction() as s:
                    position = s.get_one(Position, position_id)
                    self._event(s, "protection_placed", position, {"stop": position.stop_loss})
                if self.is_protected(position_id):
                    return ProtectOutcome.PROTECTED
                continue
            if outcome.status is SendStatus.UNKNOWN:
                with self.db.transaction() as s:
                    self._alert_unprotected(s, position_id, "esito dello stop sconosciuto")
                return ProtectOutcome.UNKNOWN
            if outcome.status is SendStatus.NOT_FOUND:
                continue  # certainly not placed: a new attempt, with new ids, is safe
            if outcome.reason is RejectReason.INSUFFICIENT_BALANCE:
                cap = self._balance_cap(position_id)
                if cap is None:
                    return ProtectOutcome.UNKNOWN
                continue
            if outcome.reason in (RejectReason.RATE_LIMIT, RejectReason.AUTH, RejectReason.CLOCK):
                # Transient: alert and retry at the next poll. Selling now would fail too
                # (rate limit, refused key) or is not needed (the clock has been resynced).
                with self.db.transaction() as s:
                    detail = messages.reject_reason(outcome.reason)
                    self._alert_unprotected(s, position_id, detail)
                return ProtectOutcome.UNKNOWN
            if outcome.reason is RejectReason.FILTER:
                self.rules.mark_stale()
            return self._exit_unprotectable(position_id, outcome, allow_exit=allow_exit)
        if self.is_protected(position_id):
            return ProtectOutcome.PROTECTED
        exhausted = SendOutcome(SendStatus.REJECTED, None, "tentativi esauriti")
        return self._exit_unprotectable(position_id, exhausted, allow_exit=allow_exit)

    def is_protected(self, position_id: int) -> bool:
        """Invariant I1: live stops cover the quantity held, rounded down to the lot step.

        A stop capped to the free balance (when the account holds slightly less
        than the books, within 1%) counts as full cover: it holds every coin there
        is. False when the quantity is too small for any stop: ``protect`` then
        sells or writes off the remainder.
        """
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            rules = self.rules.get(position.symbol)
            held = self._held_quantity(s, position)
            needed = min(floor_to_step(held, rules.step_size), rules.max_qty)
            if needed == 0:
                return False
            stops = self._orders(s, position_id, (OrderRole.STOP_LOSS,), LIVE)
            covered = sum((o.quantity - o.filled_quantity for o in stops), ZERO)
            return covered > 0 and covered >= needed * SHORTFALL_TOLERANCE - rules.step_size

    def _plan_protection(self, position_id: int, cap: Decimal | None) -> _Plan | None:
        """Save the protective order(s) as ``intent``. None if the quantity cannot carry a stop."""
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            if position.stop_loss is None:
                raise RuntimeError(f"position {position_id} has no stop loss")
            rules = self.rules.get(position.symbol)
            held = self._held_quantity(s, position)
            if cap is not None:
                held = min(held, cap)
            quantity = min(floor_to_step(held, rules.step_size), rules.max_qty)
            stop = floor_to_step(position.stop_loss, rules.tick_size)
            if self._untradeable(rules, quantity, stop):
                return None
            stop_limit = None
            if not rules.stop_market_allowed:
                buffer = self.cfg.stop_limit_buffer_pct / HUNDRED
                stop_limit = floor_to_step(stop * (1 - buffer), rules.tick_size)
            ulid = new_ulid()
            with_target = position.take_profit is not None and rules.oco_allowed
            list_id = order_list_id(self.mode, ulid) if with_target else None
            stop_type = OrderType.STOP_LOSS if stop_limit is None else OrderType.STOP_LOSS_LIMIT
            stop_order = self.desk.create(
                s,
                position,
                role=OrderRole.STOP_LOSS,
                side=OrderSide.SELL,
                order_type=stop_type,
                quantity=quantity,
                client_order_id=client_order_id(self.mode, OrderRole.STOP_LOSS, ulid),
                price=stop_limit,
                stop_price=stop,
                time_in_force=None if stop_limit is None else TimeInForce.GTC,
                list_client_order_id=list_id,
            )
            take_profit_id = None
            if with_target and position.take_profit is not None:
                target = self.desk.create(
                    s,
                    position,
                    role=OrderRole.TAKE_PROFIT,
                    side=OrderSide.SELL,
                    order_type=OrderType.LIMIT_MAKER,
                    quantity=quantity,
                    client_order_id=client_order_id(self.mode, OrderRole.TAKE_PROFIT, ulid),
                    price=floor_to_step(position.take_profit, rules.tick_size),
                    list_client_order_id=list_id,
                )
                take_profit_id = target.id
            return _Plan(stop_id=stop_order.id, take_profit_id=take_profit_id)

    def _send_protection(self, plan: _Plan) -> SendOutcome:
        if plan.take_profit_id is None:
            return self.desk.send(plan.stop_id)
        return self.desk.send_oco(plan.take_profit_id, plan.stop_id)

    def _exit_unprotectable(
        self, position_id: int, outcome: SendOutcome, *, allow_exit: bool
    ) -> ProtectOutcome:
        """The stop cannot be placed: sell at market (only alert when exits are not allowed)."""
        if outcome.reason is RejectReason.WOULD_MATCH_IMMEDIATELY:
            reason, detail = CloseReason.TAKE_PROFIT, "target già raggiunto"
        elif outcome.reason is RejectReason.WOULD_TRIGGER_IMMEDIATELY:
            reason, detail = CloseReason.STOP_LOSS, "prezzo già sotto lo stop"
        else:
            reason = CloseReason.PROTECTION_FAILED
            detail = messages.reject_reason(outcome.reason) if outcome.reason else outcome.message
        with self.db.transaction() as s:
            if not allow_exit:
                self._alert_unprotected(s, position_id, detail)
                return ProtectOutcome.UNKNOWN
            position = s.get_one(Position, position_id)
            notify(
                s,
                priority=Priority.CRITICAL,
                kind="protection",
                body=messages.protection_failed(self.mode, position.symbol, detail),
                now=self.clock.now(),
            )
        self.close_position(position_id, reason)
        return ProtectOutcome.EXITED

    def _dispose_remainder(self, position_id: int, *, allow_exit: bool) -> ProtectOutcome:
        """A quantity too small for a stop: sold at market if the exchange allows it,
        otherwise written off as dust."""
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            rules = self.rules.get(position.symbol)
            sellable = self._market_quantity(rules, self._held_quantity(s, position))
        if sellable > 0 and self._market_notional_ok(rules, sellable):
            if not allow_exit:
                with self.db.transaction() as s:
                    self._alert_unprotected(s, position_id, "quantità troppo piccola per uno stop")
                return ProtectOutcome.UNKNOWN
            with self.db.transaction() as s:
                position = s.get_one(Position, position_id)
                reason = self._reason_from_fills(s, position) or CloseReason.PROTECTION_FAILED
                self._event(s, "remainder_sold", position, {"quantity": sellable})
            self.close_position(position_id, reason)
            return ProtectOutcome.EXITED
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            reason = self._reason_from_fills(s, position) or CloseReason.PROTECTION_FAILED
            self._close_books(s, position, reason)
        return ProtectOutcome.EXITED

    def move_stop(self, position_id: int, new_stop: Decimal) -> ProtectOutcome:
        """Raise the stop of a position (trailing). A stop is never lowered."""
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            if position.status is not PositionStatus.OPEN or position.stop_loss is None:
                return ProtectOutcome.NOT_OPEN
            if new_stop <= position.stop_loss:
                return ProtectOutcome.PROTECTED
            current = [o.id for o in self._orders(s, position_id, PROTECTIVE, OPEN_ORDER_STATUSES)]
        if not self.desk.cancel(current):
            with self.db.transaction() as s:
                self._alert_unprotected(s, position_id, "spostamento dello stop non riuscito")
            return ProtectOutcome.UNKNOWN
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            old = position.stop_loss
            position.stop_loss = new_stop
            self._event(s, "stop_moved", position, {"from": old, "to": new_stop})
        return self.protect(position_id)

    # ================================================================== exits

    def close_position(
        self, position_id: int, reason: CloseReason, *, signal_record_id: int | None = None
    ) -> CloseOutcome:
        """Cancel the protection and sell the position at market."""
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            if position.status is PositionStatus.OPEN:
                position.status = PositionStatus.CLOSING
                position.close_reason = reason
                if signal_record_id is not None:
                    position.close_signal_id = signal_record_id
                self._event(s, "close_requested", position, {"reason": reason.value})
            elif position.status is not PositionStatus.CLOSING:
                return _outcome_for_status(position.status)
        return self.continue_close(position_id)

    def continue_close(self, position_id: int) -> CloseOutcome:
        """Carry a close forward (also after a restart): protection off, then sell."""
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            if position.status is not PositionStatus.CLOSING:
                return _outcome_for_status(position.status)
            exits = self._orders(s, position_id, (OrderRole.EXIT,), UNRESOLVED)
            protective = self._orders(s, position_id, PROTECTIVE, OPEN_ORDER_STATUSES)
            pending_exits = [o.id for o in exits]
            protective_ids = [o.id for o in protective]
        for order_id in pending_exits:
            self.desk.resolve(order_id)
        with self.db.transaction() as s:
            if self._orders(s, position_id, (OrderRole.EXIT,), UNRESOLVED):
                # Never sell again while the previous sale may have been executed.
                self._alert_unprotected(s, position_id, "vendita con esito sconosciuto")
                return CloseOutcome.UNKNOWN
        if protective_ids and not self.desk.cancel(protective_ids):
            with self.db.transaction() as s:
                position = s.get_one(Position, position_id)
                position.status = PositionStatus.OPEN
                position.close_reason = None
                notify(
                    s,
                    priority=Priority.WARNING,
                    kind="close",
                    body=messages.close_failed(
                        self.mode,
                        position.symbol,
                        "Lo stop non si può cancellare ora: la posizione resta aperta.",
                    ),
                    now=self.clock.now(),
                )
            return CloseOutcome.FAILED
        self.desk.settle(self.desk.orders_missing_fills(position_id), wait=True)
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            rules = self.rules.get(position.symbol)
            if self._market_quantity(rules, self._held_quantity(s, position)) == 0:
                return self._finish_close(s, position)
        return self._sell_out(position_id)

    def _sell_out(self, position_id: int) -> CloseOutcome:
        cap: Decimal | None = None
        failure = "Vendita non riuscita"
        for _attempt in range(self.cfg.exit_attempts):
            with self.db.transaction() as s:
                position = s.get_one(Position, position_id)
                rules = self.rules.get(position.symbol)
                held = self._held_quantity(s, position)
                quantity = self._market_quantity(rules, held if cap is None else min(held, cap))
                if quantity == 0:
                    return self._finish_close(s, position)
                exit_id = self.desk.create(
                    s,
                    position,
                    role=OrderRole.EXIT,
                    side=OrderSide.SELL,
                    order_type=OrderType.MARKET,
                    quantity=quantity,
                    client_order_id=client_order_id(self.mode, OrderRole.EXIT),
                ).id
            outcome = self.desk.send(exit_id)
            if outcome.status is SendStatus.PLACED:
                self.desk.sync_fills(exit_id, wait=True)
                cap = None
                continue  # a thin book can fill it in part: sell what is left
            if outcome.status is SendStatus.UNKNOWN:
                with self.db.transaction() as s:
                    self._alert_unprotected(s, position_id, "vendita con esito sconosciuto")
                return CloseOutcome.UNKNOWN
            if outcome.status is SendStatus.NOT_FOUND:
                continue  # certainly not executed: a new attempt, with a new id, is safe
            if outcome.reason is RejectReason.INSUFFICIENT_BALANCE:
                cap = self._balance_cap(position_id)
                if cap is not None:
                    continue
                with self.db.transaction() as s:
                    status = s.get_one(Position, position_id).status
                if status is PositionStatus.NEEDS_ATTENTION:
                    return CloseOutcome.NEEDS_ATTENTION
            elif outcome.reason is RejectReason.FILTER:
                self.rules.mark_stale()
            failure = f"Vendita rifiutata: {messages.reject_reason(outcome.reason)}"
            break
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            rules = self.rules.get(position.symbol)
            if self._market_quantity(rules, self._held_quantity(s, position)) == 0:
                return self._finish_close(s, position)
            position.status = PositionStatus.OPEN
            position.close_reason = None
        protected = self.protect(position_id, allow_exit=False) is ProtectOutcome.PROTECTED
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            state = "Stop ripristinato." if protected else "Posizione SENZA stop confermato."
            notify(
                s,
                priority=Priority.CRITICAL,
                kind="close",
                body=messages.close_failed(self.mode, position.symbol, f"{failure}. {state}"),
                now=self.clock.now(),
            )
        return CloseOutcome.FAILED

    def _finish_close(self, s: Session, position: Position) -> CloseOutcome:
        """Nothing left to sell: close the books with the reason that actually applies."""
        exits = self._orders(s, position.id, (OrderRole.EXIT,), None)
        sold_by_exit = any(o.filled_quantity > 0 for o in exits)
        reason = None if sold_by_exit else self._reason_from_fills(s, position)
        reason = reason or position.close_reason or CloseReason.MANUAL
        if self._close_books(s, position, reason):
            return CloseOutcome.CLOSED
        return CloseOutcome.SETTLING

    # ================================================================== monitoring

    def poll(self) -> None:
        """One monitoring pass: order states, missing fills, late orders, positions, trailing."""
        with self.db.transaction() as s:
            live = self._order_ids(s, LIVE)
            unresolved = self._order_ids(s, UNRESOLVED)
        self.desk.refresh_many(live)
        for order_id in unresolved:
            self.desk.resolve(order_id, blocking=False)
        self.desk.settle(self.desk.orders_missing_fills(), wait=False)
        self.watch_lost_entries()
        self.review_positions()
        self.update_trailing_stops()

    def review_positions(self) -> None:
        """Move every position forward according to the state of its orders."""
        with self.db.transaction() as s:
            rows = s.execute(
                select(Position.id, Position.status)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status != PositionStatus.CLOSED)
                .order_by(Position.id)
            ).all()
        for position_id, status in rows:
            if status is PositionStatus.OPENING:
                self.finish_entry(position_id)
            elif status is PositionStatus.OPEN:
                self.check_position(position_id)
            elif status is PositionStatus.CLOSING:
                with self.db.transaction() as s:
                    waiting = self._orders(s, position_id, (OrderRole.EXIT,), UNRESOLVED)
                if not waiting:
                    self.continue_close(position_id)

    def check_position(self, position_id: int) -> None:
        """An open position must be protected; a remainder too small for a stop is disposed of."""
        if not self.is_protected(position_id):
            self.protect(position_id)

    def watch_lost_entries(self) -> None:
        """Look again at entries declared not found while their slot is still held."""
        with self.db.transaction() as s:
            rows = s.execute(
                select(Order.id, Order.symbol, Order.client_order_id)
                .join(Position, Position.id == Order.position_id)
                .where(Order.mode == self.mode, Order.venue == self.venue)
                .where(Order.role == OrderRole.ENTRY, Order.status == OrderStatus.NOT_FOUND)
                .where(Position.status == PositionStatus.OPENING)
            ).all()
        for order_id, symbol, client in rows:
            try:
                snapshot = self.adapter.fetch_order(symbol, client)
            except ExchangeError:
                continue  # still absent, or no answer: the watch window decides
            with self.db.transaction() as s:
                order = s.get_one(Order, order_id)
                if self.desk.apply_snapshot(order, snapshot):
                    position = s.get_one(Position, order.position_id)
                    self._event(s, "late_order_found", position, {"order": client})
                    notify(
                        s,
                        priority=Priority.WARNING,
                        kind="order",
                        body=messages.needs_attention(
                            self.mode,
                            symbol,
                            "Un ingresso dato per perso è comparso in ritardo: lo gestisco io.",
                        ),
                        now=self.clock.now(),
                    )

    def update_trailing_stops(self) -> None:
        """Raise trailing stops behind the highest bid seen since the entry."""
        with self.db.transaction() as s:
            rows = s.execute(
                select(Position.id, Position.symbol)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status == PositionStatus.OPEN)
                .where(Position.trailing_stop_pct.is_not(None))
            ).all()
        for position_id, symbol in rows:
            try:
                bid = self.adapter.fetch_quote(symbol).bid
            except ExchangeError:
                continue
            with self.db.transaction() as s:
                position = s.get_one(Position, position_id)
                if position.trailing_stop_pct is None or position.stop_loss is None:
                    continue
                rules = self.rules.get(symbol)
                high = max(position.trail_high or bid, bid)
                position.trail_high = high
                distance = 1 - position.trailing_stop_pct / HUNDRED
                candidate = floor_to_step(high * distance, rules.tick_size)
                threshold = position.stop_loss * (1 + self.cfg.trail_min_move_pct / HUNDRED)
                move = threshold < candidate < bid
            if move:
                self.move_stop(position_id, candidate)

    def mark_needs_attention(self, position_id: int, detail: str) -> None:
        """Freeze a position whose state the bot cannot fix safely, and alert the user."""
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            if position.status is PositionStatus.CLOSED:
                return
            position.status = PositionStatus.NEEDS_ATTENTION
            notify(
                s,
                priority=Priority.CRITICAL,
                kind="attention",
                body=messages.needs_attention(self.mode, position.symbol, detail),
                now=self.clock.now(),
                throttle_key=f"attention:{position_id}",
            )
            self._event(s, "needs_attention", position, {"detail": detail})

    # ================================================================== books

    def held_quantity(self, position_id: int) -> Decimal:
        """Base quantity held by a position, including executions not yet imported."""
        with self.db.transaction() as s:
            return self._held_quantity(s, s.get_one(Position, position_id))

    def _held_quantity(self, s: Session, position: Position) -> Decimal:
        held = position.quantity
        for order in self._orders(s, position.id, None, None):
            missing = self.desk.missing_quantity(s, order)
            if missing > 0:
                held += missing * (1 - self.fee_rate) if order.side is OrderSide.BUY else -missing
        return max(held, ZERO)

    def _close_books(
        self, s: Session, position: Position, reason: CloseReason, *, announce: bool = True
    ) -> bool:
        """Mark the position closed. Refused (False) while executions are still missing."""
        orders = self._orders(s, position.id, None, None)
        if any(self.desk.missing_quantity(s, o) > 0 for o in orders):
            return False
        if position.quantity > 0:
            write_off_dust(position)
        position.status = PositionStatus.CLOSED
        position.closed_at = self.clock.now()
        position.close_reason = reason
        data = {"reason": reason.value, "pnl": position.realized_pnl}
        self._event(s, "position_closed", position, data)
        if announce:
            notify(
                s,
                priority=Priority.INFO,
                kind="close",
                body=messages.position_closed(
                    self.mode,
                    position.symbol,
                    position.strategy,
                    reason,
                    position.realized_pnl,
                    self.quote_asset,
                ),
                now=self.clock.now(),
            )
        return True

    def _reason_from_fills(self, s: Session, position: Position) -> CloseReason | None:
        """Stop loss, trailing stop or take profit, if a protective order sold something."""
        protective = self._orders(s, position.id, PROTECTIVE, None)
        sold = [o for o in protective if o.filled_quantity > 0]
        if not sold:
            return None
        if sold[-1].role is OrderRole.TAKE_PROFIT:
            return CloseReason.TAKE_PROFIT
        trailed = (
            position.trailing_stop_pct is not None
            and position.initial_stop_loss is not None
            and position.stop_loss is not None
            and position.stop_loss > position.initial_stop_loss
        )
        return CloseReason.TRAILING_STOP if trailed else CloseReason.STOP_LOSS

    def _balance_cap(self, position_id: int) -> Decimal | None:
        """Free base balance after an "insufficient balance" rejection.

        Within rounding of the quantity held it becomes the quantity to use. A
        real shortfall (coins sold outside the bot) freezes the position. None
        when the order cannot be retried.
        """
        # Executions not imported yet make the quantity held an estimate: import them first.
        self.desk.settle(self.desk.orders_missing_fills(position_id), wait=True)
        with self.db.transaction() as s:
            position = s.get_one(Position, position_id)
            held = self._held_quantity(s, position)
            base = position.symbol.split("/")[0]
        try:
            balance = self.adapter.fetch_balances().get(base)
        except ExchangeError:
            with self.db.transaction() as s:
                self._alert_unprotected(s, position_id, "saldo non leggibile")
            return None
        free = ZERO if balance is None else balance.free
        if free >= held * SHORTFALL_TOLERANCE:
            return free
        self.mark_needs_attention(
            position_id,
            f"Saldo {base} disponibile ({messages.num(free)}) inferiore alla posizione "
            f"({messages.num(held)}): operazioni manuali sul conto?",
        )
        return None

    # ================================================================== helpers

    def _untradeable(self, rules: SymbolRules, quantity: Decimal, price: Decimal) -> bool:
        return quantity <= 0 or quantity < rules.min_qty or quantity * price < rules.min_notional

    def _market_quantity(self, rules: SymbolRules, held: Decimal) -> Decimal:
        step = rules.market_step_size or rules.step_size
        minimum = rules.market_min_qty or rules.min_qty
        maximum = rules.market_max_qty or rules.max_qty
        quantity = min(floor_to_step(held, step), maximum)
        return quantity if quantity > 0 and quantity >= minimum else ZERO

    def _market_notional_ok(self, rules: SymbolRules, quantity: Decimal) -> bool:
        if not rules.apply_min_notional_to_market:
            return True
        try:
            bid = self.adapter.fetch_quote(rules.symbol).bid
        except ExchangeError:
            return False
        return quantity * bid >= rules.min_notional

    def _alert_unprotected(self, s: Session, position_id: int, detail: str) -> None:
        position = s.get_one(Position, position_id)
        notify(
            s,
            priority=Priority.CRITICAL,
            kind="protection",
            body=messages.unprotected(self.mode, position.symbol, detail),
            now=self.clock.now(),
            throttle_key=f"unprotected:{position_id}",
        )
        self._event(s, "position_unprotected", position, {"detail": detail})

    def _entry_order(self, s: Session, position_id: int) -> Order:
        entry = s.scalars(
            select(Order)
            .where(Order.position_id == position_id, Order.role == OrderRole.ENTRY)
            .order_by(Order.id.desc())
        ).first()
        if entry is None:
            raise RuntimeError(f"position {position_id} has no entry order")
        return entry

    def _orders(
        self,
        s: Session,
        position_id: int,
        roles: Sequence[OrderRole] | None,
        statuses: Sequence[OrderStatus] | None,
    ) -> list[Order]:
        query = select(Order).where(Order.position_id == position_id)
        if roles is not None:
            query = query.where(Order.role.in_(roles))
        if statuses is not None:
            query = query.where(Order.status.in_(statuses))
        return list(s.scalars(query.order_by(Order.id)))

    def _order_ids(self, s: Session, statuses: Sequence[OrderStatus]) -> list[int]:
        return list(
            s.scalars(
                select(Order.id)
                .where(Order.mode == self.mode, Order.venue == self.venue)
                .where(Order.status.in_(statuses))
                .order_by(Order.id)
            )
        )

    def _event(
        self, s: Session, event_type: str, position: Position, data: Mapping[str, object]
    ) -> None:
        record_event(
            s,
            actor=ACTOR,
            event_type=event_type,
            mode=self.mode,
            entity_type="position",
            entity_id=position.id,
            data={"symbol": position.symbol, "strategy": position.strategy, **data},
            ts=self.clock.now(),
        )


def _outcome_for_status(status: PositionStatus) -> CloseOutcome:
    """What a close request returns for a position that is not (or no longer) closing."""
    return {
        PositionStatus.CLOSED: CloseOutcome.ALREADY_CLOSED,
        PositionStatus.OPENING: CloseOutcome.BUSY,
        PositionStatus.NEEDS_ATTENTION: CloseOutcome.NEEDS_ATTENTION,
    }.get(status, CloseOutcome.FAILED)
