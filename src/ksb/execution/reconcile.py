"""Reconciliation: compare the books with the exchange and repair what can be repaired safely.

Runs in the engine process, between two engine steps: at startup (no entries
until a run is complete) and every 60 seconds. It checks the invariants of
docs/ARCHITECTURE.md §5.4:

- I1  open positions have live stops covering what they hold, and no more. Missing
      cover is placed again by the engine; excess cover would also sell coins that
      are not the bot's (the account is shared), so it is cancelled and placed again;
- I3  for each asset the account holds at least what the bot's positions hold,
      otherwise the positions are frozen (``needs_attention``) and the user alerted;
- I4  every open ``KSB-`` order of this mode is in the books. An unknown entry is
      cancelled; any other unknown order is left in place (it may be protecting
      coins), its symbol blocked and the user alerted. An order that was declared
      not found and shows up is adopted; one the books consider finished is cancelled;
- I5  every position comes from a recorded Risk Manager decision.

I2 (one position per strategy and symbol) is enforced by a unique index.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.core.enums import OrderRole, OrderStatus, PositionStatus, Priority
from ksb.core.ids import IdRole, parse_client_order_id
from ksb.core.numbers import floor_to_step
from ksb.db.models import Event, Order, Position
from ksb.execution.adapters.base import Balance, ExchangeError, OrderNotFound, OrderSnapshot
from ksb.execution.engine import PROTECTIVE, SHORTFALL_TOLERANCE, ExecutionEngine
from ksb.execution.orders import LIVE, UNRESOLVED
from ksb.observability import messages
from ksb.observability.audit import notify, record_event
from ksb.observability.logging import get_logger

ZERO = Decimal(0)
ACTOR = "reconciler"


@dataclass
class ReconcileReport:
    """Outcome of one run. Texts are in Italian: the runtime may show them to the user."""

    complete: bool = True  # the exchange answered every question
    blocked_symbols: set[str] = field(default_factory=set)  # no new entries on these
    problems: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    balances: dict[str, Balance] = field(default_factory=dict, compare=False)  # read at start

    def block(self, symbol: str, problem: str) -> None:
        self.blocked_symbols.add(symbol)
        self.problems.append(problem)


class Reconciler:
    """Checks the books of one mode on one venue against the exchange."""

    def __init__(self, engine: ExecutionEngine) -> None:
        self.engine = engine
        self.desk = engine.desk
        self.db = engine.db
        self.adapter = engine.adapter
        self.mode = engine.mode
        self.venue = engine.venue
        self.clock = engine.clock
        self.log = get_logger("reconcile")

    def run(self, *, startup: bool = False) -> ReconcileReport:
        """One pass. With ``startup``, orders of unknown outcome are looked up until their
        grace period is over instead of once."""
        report = ReconcileReport()
        balances = self._read_balances(report)  # first of all: see _check_balances
        report.balances = dict(balances or {})
        self._abandon_intents(report)
        for order_id in self._order_ids(UNRESOLVED):
            self.desk.resolve(order_id, blocking=startup)
        self.desk.refresh_many(self._order_ids(LIVE))
        if not self.desk.settle(self.desk.orders_missing_fills(), wait=False):
            report.complete = False
            report.problems.append("esecuzioni non ancora comunicate dall'exchange")
        self._check_exchange_orders(report)
        self.engine.review_positions()
        self._check_coverage(report)
        if balances is not None:
            self._check_balances(balances, report)
        self._check_unresolved(report)
        self._check_decisions(report)
        self._check_frozen(report)
        if report.problems:
            self.log.warning(
                "reconcile_problems", problems=report.problems, complete=report.complete
            )
        return report

    # ------------------------------------------------------------------ orders

    def _abandon_intents(self, report: ReconcileReport) -> None:
        """Between two engine steps an ``intent`` was never sent (the engine sends right
        after saving it): it is a leftover of a crash. Sending it late would act on an old
        decision, so it is cancelled locally; ``review_positions`` carries the position on."""
        with self.db.transaction() as s:
            intents = s.scalars(
                select(Order)
                .where(Order.mode == self.mode, Order.venue == self.venue)
                .where(Order.status == OrderStatus.INTENT)
            ).all()
            for order in intents:
                self.desk.abandon(order, "mai inviato (riavvio)")
                self._event(s, "intent_abandoned", "order", order.client_order_id)
                report.actions.append(f"{order.client_order_id}: mai inviato, annullato")

    def _check_exchange_orders(self, report: ReconcileReport) -> None:
        """I4: the open orders of the whole account against the books."""
        try:
            snapshots = [
                o for o in self.adapter.fetch_open_orders() if self._is_ours(o.client_order_id)
            ]
        except ExchangeError as exc:
            report.complete = False
            report.problems.append(f"ordini aperti non leggibili: {exc}")
            return
        unknown: list[OrderSnapshot] = []
        stray: list[OrderSnapshot] = []
        with self.db.transaction() as s:
            ids = [snapshot.client_order_id for snapshot in snapshots]
            known = {
                order.client_order_id: order
                for order in s.scalars(select(Order).where(Order.client_order_id.in_(ids)))
            }
            for snapshot in snapshots:
                order = known.get(snapshot.client_order_id)
                if order is None:
                    unknown.append(snapshot)
                    continue
                position = s.get_one(Position, order.position_id)
                if position.status is PositionStatus.CLOSED:
                    stray.append(snapshot)  # the position is over: it could only sell user coins
                elif order.status in LIVE:
                    continue
                elif order.status in (*UNRESOLVED, OrderStatus.NOT_FOUND):
                    # It exists after all: the books take its real state and the
                    # engine deals with it (an excess stop is replaced below).
                    self.desk.apply_snapshot(order, snapshot)
                    self._event(
                        s,
                        "order_adopted",
                        "order",
                        order.client_order_id,
                        {"status": snapshot.status.value},
                    )
                    report.actions.append(f"{order.client_order_id}: ritrovato e adottato")
                else:
                    stray.append(snapshot)
        for snapshot in unknown:
            self._handle_unknown(snapshot, report)
        for snapshot in stray:
            self._cancel_stray(snapshot, report)

    def _handle_unknown(self, snapshot: OrderSnapshot, report: ReconcileReport) -> None:
        """A ``KSB-`` order the books have never seen (e.g. a database restored from a backup).

        An entry has no approved decision behind it: cancelled. Any other order may be
        protecting coins of a position the books lost: left in place for the user.
        """
        symbol, client = snapshot.symbol, snapshot.client_order_id
        parsed = parse_client_order_id(client)
        entry = parsed is not None and parsed.role is IdRole.ENTRY
        cancelled = False
        if entry:
            try:
                self.adapter.cancel_order(symbol, client)
                cancelled = True
            except OrderNotFound:
                cancelled = True  # no longer open
            except ExchangeError as exc:
                report.complete = False
                report.block(symbol, f"{client}: ingresso sconosciuto non cancellato ({exc})")
            if cancelled:
                report.actions.append(f"{client}: ingresso sconosciuto cancellato")
        else:
            report.block(symbol, f"{client}: ordine sconosciuto lasciato al suo posto")
        with self.db.transaction() as s:
            if not self._seen(s, "unknown_order_found", client):
                self._event(
                    s,
                    "unknown_order_found",
                    "order",
                    client,
                    {"symbol": symbol, "filled": snapshot.filled_quantity},
                )
                body = (
                    messages.unknown_entry(
                        self.mode,
                        symbol,
                        client,
                        cancelled=cancelled,
                        filled=snapshot.filled_quantity,
                    )
                    if entry
                    else messages.unknown_order(self.mode, symbol, client)
                )
                notify(
                    s,
                    priority=Priority.CRITICAL,
                    kind="reconciliation",
                    body=body,
                    now=self.clock.now(),
                )
            if cancelled:
                self._event(s, "unknown_entry_cancelled", "order", client)

    def _cancel_stray(self, snapshot: OrderSnapshot, report: ReconcileReport) -> None:
        """Open on the exchange, but finished in the books or belonging to a closed position
        (e.g. declared not found and showing up after the close): the bot no longer wants it."""
        symbol, client = snapshot.symbol, snapshot.client_order_id
        try:
            self.adapter.cancel_order(symbol, client)
        except OrderNotFound:
            pass  # closed in the meantime (an OCO leg goes with the rest of its list)
        except ExchangeError as exc:
            report.complete = False
            report.block(symbol, f"{client}: chiuso per il bot ma aperto, non cancellato ({exc})")
            return
        report.actions.append(f"{client}: chiuso per il bot, cancellato sull'exchange")
        with self.db.transaction() as s:
            order_id = s.scalars(select(Order.id).where(Order.client_order_id == client)).one()
        self.desk.refresh(order_id)  # the books take the final state, unless they hold one
        with self.db.transaction() as s:
            filled = max(s.get_one(Order, order_id).filled_quantity, snapshot.filled_quantity)
            self._event(s, "stray_order_cancelled", "order", client, {"filled": filled})
            notify(
                s,
                priority=Priority.CRITICAL if filled > 0 else Priority.WARNING,
                kind="reconciliation",
                body=messages.stray_order(self.mode, symbol, client, filled),
                now=self.clock.now(),
            )

    def _check_unresolved(self, report: ReconcileReport) -> None:
        """Orders whose existence is still unknown: no new order on their symbol."""
        with self.db.transaction() as s:
            rows = s.execute(
                select(Order.client_order_id, Order.symbol)
                .where(Order.mode == self.mode, Order.venue == self.venue)
                .where(Order.status.in_(UNRESOLVED))
            ).all()
        for client, symbol in rows:
            report.complete = False
            report.block(symbol, f"{client}: esito ancora sconosciuto")

    # ------------------------------------------------------------------ positions

    def _check_coverage(self, report: ReconcileReport) -> None:
        """I1 both ways. ``review_positions`` has already placed missing stops; here an
        excess (two stops, or a stop larger than the position) is replaced."""
        for position_id in self._position_ids((PositionStatus.OPEN,)):
            with self.db.transaction() as s:
                symbol = s.get_one(Position, position_id).symbol
                step = self.engine.rules.get(symbol).step_size
                live = s.scalars(
                    select(Order)
                    .where(Order.position_id == position_id)
                    .where(Order.role.in_(PROTECTIVE), Order.status.in_(LIVE))
                ).all()
                cover: dict[OrderRole, Decimal] = defaultdict(lambda: ZERO)
                for order in live:
                    cover[order.role] += order.quantity - order.filled_quantity
                live_ids = [order.id for order in live]
            held = floor_to_step(self.engine.held_quantity(position_id), step)
            if max(cover[OrderRole.STOP_LOSS], cover[OrderRole.TAKE_PROFIT]) > held:
                report.actions.append(f"posizione {position_id}: protezione in eccesso sostituita")
                if not self.desk.cancel(live_ids):
                    report.block(symbol, f"posizione {position_id}: stop in eccesso non cancellato")
                    continue
                self.engine.protect(position_id)
            with self.db.transaction() as s:
                still_open = s.get_one(Position, position_id).status is PositionStatus.OPEN
            if still_open and not self.engine.is_protected(position_id):
                report.block(symbol, f"posizione {position_id}: stop non confermato")

    def _check_balances(self, balances: Mapping[str, Balance], report: ReconcileReport) -> None:
        """I3: for each asset, the account holds at least what the bot's positions hold.

        The balances are read at the start of the run, before any order is refreshed.
        In the engine process nothing buys during a run, and a stop that sells during
        it lowers what the books hold, never what the snapshot holds: it cannot look
        like missing coins. Assets with an order of unknown outcome are skipped, as
        their quantity is not known yet.
        """
        held: dict[str, Decimal] = defaultdict(lambda: ZERO)
        members: dict[str, list[int]] = defaultdict(list)
        held_statuses = (PositionStatus.OPEN, PositionStatus.CLOSING)
        with self.db.transaction() as s:
            rows = s.execute(
                select(Position.id, Position.symbol)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status.in_(held_statuses))
            ).all()
            pending = s.scalars(
                select(Order.symbol)
                .join(Position, Position.id == Order.position_id)
                .where(Order.mode == self.mode, Order.venue == self.venue)
                .where(Order.status.in_(UNRESOLVED), Position.status != PositionStatus.CLOSED)
            ).all()
        uncertain = {_base(symbol) for symbol in pending}
        for position_id, symbol in rows:
            held[_base(symbol)] += self.engine.held_quantity(position_id)
            members[_base(symbol)].append(position_id)
        for asset, quantity in held.items():
            if asset in uncertain:
                continue
            balance = balances.get(asset)
            total = ZERO if balance is None else balance.total
            if total >= quantity * SHORTFALL_TOLERANCE:
                continue
            report.problems.append(f"{asset}: sul conto {total}, nelle posizioni {quantity}")
            detail = (
                f"Sul conto ci sono {messages.num(total)} {asset}, le posizioni del bot ne "
                f"contano {messages.num(quantity)}: operazioni manuali? Posizione congelata."
            )
            for position_id in members[asset]:
                self.engine.mark_needs_attention(position_id, detail)

    def _check_decisions(self, report: ReconcileReport) -> None:
        """I5: every position comes from a recorded Risk Manager decision."""
        with self.db.transaction() as s:
            rows = s.execute(
                select(Position.id, Position.symbol)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status != PositionStatus.CLOSED)
                .where(Position.risk_decision_id.is_(None))
            ).all()
            for position_id, symbol in rows:
                report.block(symbol, f"posizione {position_id}: nessuna decisione del Risk Manager")
                if not self._seen(s, "missing_risk_decision", str(position_id), "position"):
                    self._event(s, "missing_risk_decision", "position", position_id)
                    notify(
                        s,
                        priority=Priority.CRITICAL,
                        kind="reconciliation",
                        body=messages.missing_risk_decision(self.mode, symbol, position_id),
                        now=self.clock.now(),
                    )

    def _check_frozen(self, report: ReconcileReport) -> None:
        with self.db.transaction() as s:
            rows = s.execute(
                select(Position.id, Position.symbol)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status == PositionStatus.NEEDS_ATTENTION)
            ).all()
        for position_id, symbol in rows:
            report.block(symbol, f"posizione {position_id}: serve il tuo intervento")

    # ------------------------------------------------------------------ helpers

    def _read_balances(self, report: ReconcileReport) -> dict[str, Balance] | None:
        try:
            return self.adapter.fetch_balances()
        except ExchangeError as exc:
            report.complete = False
            report.problems.append(f"saldi non leggibili: {exc}")
            return None

    def _is_ours(self, client_order_id: str) -> bool:
        """Orders without the ``KSB-`` prefix are the user's and are never touched."""
        parsed = parse_client_order_id(client_order_id)
        return parsed is not None and parsed.mode is self.mode

    def _order_ids(self, statuses: tuple[OrderStatus, ...]) -> list[int]:
        with self.db.transaction() as s:
            return list(
                s.scalars(
                    select(Order.id)
                    .where(Order.mode == self.mode, Order.venue == self.venue)
                    .where(Order.status.in_(statuses))
                    .order_by(Order.id)
                )
            )

    def _position_ids(self, statuses: tuple[PositionStatus, ...]) -> list[int]:
        with self.db.transaction() as s:
            return list(
                s.scalars(
                    select(Position.id)
                    .where(Position.mode == self.mode, Position.venue == self.venue)
                    .where(Position.status.in_(statuses))
                    .order_by(Position.id)
                )
            )

    @staticmethod
    def _seen(s: Session, event_type: str, entity_id: str, entity_type: str = "order") -> bool:
        """True if this anomaly was already recorded: the user is alerted once, not every run."""
        found = s.scalars(
            select(Event.id)
            .where(Event.entity_type == entity_type, Event.entity_id == entity_id)
            .where(Event.event_type == event_type)
            .limit(1)
        ).first()
        return found is not None

    def _event(
        self,
        s: Session,
        event_type: str,
        entity_type: str,
        entity_id: str | int,
        data: Mapping[str, object] | None = None,
    ) -> None:
        record_event(
            s,
            actor=ACTOR,
            event_type=event_type,
            mode=self.mode,
            entity_type=entity_type,
            entity_id=entity_id,
            data=dict(data or {}),
            ts=self.clock.now(),
        )


def _base(symbol: str) -> str:
    return symbol.split("/")[0]
