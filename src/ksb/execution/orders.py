"""Order mechanics: write-ahead sending, the lost-response protocol, tracking, fills.

Every order follows the same path:

1. the caller saves it as ``intent``, in the transaction that decides it;
2. ``send`` marks it ``submitting`` and commits *before* the request leaves, so
   after a crash ``intent`` means "never sent" and ``submitting`` "maybe sent";
3. an answer stores the exchange state, a rejection stores ``rejected``, and no
   answer stores ``unknown`` and starts ``resolve``: the order is looked up by
   client order id, with backoff, until ``submitted_at`` + grace period, then
   once more. Only an exchange that still says "does not exist" makes it
   ``not_found``; a lookup that fails leaves it ``unknown``. It is never guessed.

No database transaction is held open while waiting for the exchange.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.config.settings import ExecutionSettings
from ksb.core.enums import (
    TERMINAL_ORDER_STATUSES,
    Mode,
    OrderRole,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionStatus,
    Priority,
    TimeInForce,
)
from ksb.core.numbers import derived
from ksb.core.timeutil import Clock
from ksb.db.models import Fill, Order, Position
from ksb.db.session import Database
from ksb.execution.adapters.base import (
    BrokerAdapter,
    ExchangeError,
    ExecutedTrade,
    OcoRequest,
    OrderNotFound,
    OrderRejected,
    OrderRequest,
    OrderSnapshot,
    RejectReason,
)
from ksb.execution.health import RulesBook
from ksb.observability import messages
from ksb.observability.audit import notify, record_event
from ksb.observability.logging import get_logger
from ksb.portfolio.accounting import apply_trade, fee_in_quote

ZERO = Decimal(0)
LIVE = (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)
UNRESOLVED = (OrderStatus.SUBMITTING, OrderStatus.UNKNOWN)
ACTOR = "engine"
_ERROR_LENGTH = 500


class SendStatus(StrEnum):
    PLACED = "placed"  # the exchange has the order, whatever its state now
    REJECTED = "rejected"  # refused: it certainly does not exist
    NOT_FOUND = "not_found"  # no answer, and still absent after the grace period
    UNKNOWN = "unknown"  # no answer, and the lookups failed too


@dataclass(frozen=True, slots=True)
class SendOutcome:
    status: SendStatus
    reason: RejectReason | None = None
    message: str = ""


def rejection_reason(order: Order) -> RejectReason | None:
    """Reason of a rejected order, read back from ``last_error`` (``"<reason>: <message>"``)."""
    if order.status is not OrderStatus.REJECTED or not order.last_error:
        return None
    try:
        return RejectReason(order.last_error.split(":", 1)[0])
    except ValueError:
        return None


def outcome_of(order: Order) -> SendOutcome:
    """The send outcome that an order's stored state corresponds to."""
    if order.status in UNRESOLVED or order.status is OrderStatus.INTENT:
        return SendOutcome(SendStatus.UNKNOWN)
    if order.status is OrderStatus.REJECTED:
        return SendOutcome(SendStatus.REJECTED, rejection_reason(order), order.last_error or "")
    if order.status is OrderStatus.NOT_FOUND:
        return SendOutcome(SendStatus.NOT_FOUND)
    return SendOutcome(SendStatus.PLACED)


class OrderDesk:
    """Sends and tracks the orders of one mode on one venue (engine process only)."""

    def __init__(
        self,
        *,
        db: Database,
        adapter: BrokerAdapter,
        rules: RulesBook,
        mode: Mode,
        config: ExecutionSettings,
        clock: Clock,
    ) -> None:
        self.db = db
        self.adapter = adapter
        self.rules = rules
        self.mode = mode
        self.venue = adapter.venue
        self.cfg = config
        self.clock = clock
        self.log = get_logger("orders")

    # ------------------------------------------------------------------ creating

    def create(
        self,
        s: Session,
        position: Position,
        *,
        role: OrderRole,
        side: OrderSide,
        order_type: OrderType,
        quantity: Decimal,
        client_order_id: str,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
        time_in_force: TimeInForce | None = None,
        list_client_order_id: str | None = None,
    ) -> Order:
        """Save a new order as ``intent`` (not sent)."""
        order = Order(
            mode=self.mode,
            venue=self.venue,
            symbol=position.symbol,
            client_order_id=client_order_id,
            list_client_order_id=list_client_order_id,
            position_id=position.id,
            risk_decision_id=position.risk_decision_id,
            role=role,
            side=side,
            order_type=order_type,
            time_in_force=time_in_force,
            quantity=quantity,
            price=price,
            stop_price=stop_price,
            status=OrderStatus.INTENT,
        )
        s.add(order)
        s.flush()
        return order

    def abandon(self, order: Order, why: str) -> None:
        """Cancel an ``intent`` order locally: it was never sent, the exchange is not asked."""
        if order.status is not OrderStatus.INTENT:
            raise RuntimeError(f"{order.client_order_id} is {order.status}: it may have been sent")
        order.status = OrderStatus.CANCELED
        order.completed_at = self.clock.now()
        order.last_error = why[:_ERROR_LENGTH]

    # ------------------------------------------------------------------ sending

    def send(self, order_id: int) -> SendOutcome:
        """Send one ``intent`` order. On a lost response, runs the lookup protocol."""
        with self.db.transaction() as s:
            order = s.get_one(Order, order_id)
            if order.status is not OrderStatus.INTENT:
                raise RuntimeError(f"{order.client_order_id} is {order.status}, not intent")
            self._mark_submitting(order)
            request = OrderRequest(
                client_order_id=order.client_order_id,
                symbol=order.symbol,
                side=order.side,
                order_type=order.order_type,
                quantity=order.quantity,
                price=order.price,
                stop_price=order.stop_price,
                time_in_force=order.time_in_force,
            )
        try:
            snapshot = self.adapter.place_order(request)
        except OrderRejected as exc:
            self._store_rejection((order_id,), exc)
            return SendOutcome(SendStatus.REJECTED, exc.reason, str(exc))
        except ExchangeError as exc:
            self._store_unknown((order_id,), exc)
            return self.resolve(order_id)
        prices = self._fee_prices(snapshot.symbol, snapshot.trades)
        with self.db.transaction() as s:
            order = s.get_one(Order, order_id)
            self.apply_snapshot(order, snapshot)
            self._ingest(s, order, snapshot.trades, prices)
        return SendOutcome(SendStatus.PLACED)

    def send_oco(self, take_profit_id: int, stop_id: int) -> SendOutcome:
        """Send a protective OCO (take profit + stop). The stop leg decides the outcome."""
        with self.db.transaction() as s:
            target = s.get_one(Order, take_profit_id)
            stop = s.get_one(Order, stop_id)
            for leg in (target, stop):
                if leg.status is not OrderStatus.INTENT:
                    raise RuntimeError(f"{leg.client_order_id} is {leg.status}, not intent")
            if target.price is None or stop.stop_price is None or stop.list_client_order_id is None:
                raise RuntimeError("incomplete OCO legs")
            for leg in (target, stop):
                self._mark_submitting(leg)
            request = OcoRequest(
                list_client_order_id=stop.list_client_order_id,
                symbol=stop.symbol,
                quantity=stop.quantity,
                take_profit_client_order_id=target.client_order_id,
                take_profit_price=target.price,
                stop_client_order_id=stop.client_order_id,
                stop_price=stop.stop_price,
                stop_limit_price=stop.price,
            )
        try:
            target_snapshot, stop_snapshot = self.adapter.place_oco(request)
        except OrderRejected as exc:
            self._store_rejection((take_profit_id, stop_id), exc)
            return SendOutcome(SendStatus.REJECTED, exc.reason, str(exc))
        except ExchangeError as exc:
            self._store_unknown((take_profit_id, stop_id), exc)
            outcome = self.resolve(stop_id)
            if outcome.status is SendStatus.PLACED:
                self.resolve(take_profit_id, blocking=False)
            elif outcome.status is SendStatus.NOT_FOUND:
                # Both legs are created together: no stop leg means no list at all.
                with self.db.transaction() as s:
                    self._store_not_found(s, s.get_one(Order, take_profit_id))
            return outcome
        with self.db.transaction() as s:
            self.apply_snapshot(s.get_one(Order, take_profit_id), target_snapshot)
            self.apply_snapshot(s.get_one(Order, stop_id), stop_snapshot)
        return SendOutcome(SendStatus.PLACED)

    # ------------------------------------------------------------------ lost responses

    def resolve(self, order_id: int, *, blocking: bool = True) -> SendOutcome:
        """Find out whether an order with an unknown outcome exists.

        ``blocking``: keep looking (with backoff) until the grace period is over.
        Otherwise a single lookup; the caller tries again later.
        """
        with self.db.transaction() as s:
            order = s.get_one(Order, order_id)
            if order.status not in UNRESOLVED:
                return outcome_of(order)
            symbol, client = order.symbol, order.client_order_id
            started = order.submitted_at or self.clock.now()
        deadline = started + timedelta(seconds=self.cfg.unknown_grace_seconds)
        delay = self.cfg.lookup_backoff_initial_seconds
        while True:
            now = self.clock.now()
            final = now >= deadline
            try:
                snapshot = self.adapter.fetch_order(symbol, client)
            except OrderNotFound:
                if final:
                    with self.db.transaction() as s:
                        self._store_not_found(s, s.get_one(Order, order_id))
                    return SendOutcome(SendStatus.NOT_FOUND)
            except ExchangeError as exc:
                if final or not blocking:
                    self._lookup_failed(order_id, exc, alert=final)
                    return SendOutcome(SendStatus.UNKNOWN)
            else:
                with self.db.transaction() as s:
                    order = s.get_one(Order, order_id)
                    self.apply_snapshot(order, snapshot)
                    self._order_event(s, "order_found", order, {"status": snapshot.status.value})
                return SendOutcome(SendStatus.PLACED)
            if not blocking:
                return SendOutcome(SendStatus.UNKNOWN)
            self.clock.sleep(min(delay, (deadline - now).total_seconds()))
            delay = min(delay * 2, self.cfg.lookup_backoff_max_seconds)

    # ------------------------------------------------------------------ tracking

    def apply_snapshot(self, order: Order, snapshot: OrderSnapshot) -> bool:
        """Store the exchange state of an order. Returns True if it changed.

        States only move forward: a snapshot older than what is stored (a stale
        read) is ignored. A ``not_found`` order that shows up is adopted.
        """
        if snapshot.client_order_id != order.client_order_id:
            raise ValueError("snapshot of another order")
        now = self.clock.now()
        order.last_checked_at = now
        final = (
            order.status in TERMINAL_ORDER_STATUSES and order.status is not OrderStatus.NOT_FOUND
        )
        if final and snapshot.status is not order.status:
            self.log.warning(
                "stale_snapshot_ignored",
                client_order_id=order.client_order_id,
                stored=order.status.value,
                received=snapshot.status.value,
            )
            return False
        if snapshot.filled_quantity < order.filled_quantity:
            self.log.warning("stale_fill_quantity_ignored", client_order_id=order.client_order_id)
            return False
        order.exchange_order_id = snapshot.exchange_order_id
        if snapshot.exchange_list_id is not None:
            order.exchange_order_list_id = snapshot.exchange_list_id
        changed = (
            snapshot.status is not order.status or snapshot.filled_quantity != order.filled_quantity
        )
        order.status = snapshot.status
        order.filled_quantity = snapshot.filled_quantity
        if snapshot.filled_quantity > 0:
            order.avg_fill_price = derived(snapshot.cumulative_quote / snapshot.filled_quantity)
        if snapshot.status in TERMINAL_ORDER_STATUSES and order.completed_at is None:
            order.completed_at = now
        return changed

    def refresh(self, order_id: int) -> bool:
        """Read one order from the exchange and store it. False if there was no answer."""
        with self.db.transaction() as s:
            order = s.get_one(Order, order_id)
            symbol, client = order.symbol, order.client_order_id
        try:
            snapshot = self.adapter.fetch_order(symbol, client)
        except ExchangeError as exc:
            self.log.warning("order_refresh_failed", client_order_id=client, error=str(exc))
            return False
        with self.db.transaction() as s:
            self.apply_snapshot(s.get_one(Order, order_id), snapshot)
        return True

    def refresh_many(self, order_ids: Sequence[int]) -> None:
        """Refresh live orders: one open-orders request per symbol, then one lookup per order
        that is no longer open (it was filled, cancelled or expired)."""
        if not order_ids:
            return
        with self.db.transaction() as s:
            rows = s.execute(
                select(Order.id, Order.symbol, Order.client_order_id).where(Order.id.in_(order_ids))
            ).all()
        by_symbol: dict[str, list[tuple[int, str]]] = defaultdict(list)
        for order_id, symbol, client in rows:
            by_symbol[symbol].append((order_id, client))
        for symbol, members in by_symbol.items():
            try:
                open_orders = {o.client_order_id: o for o in self.adapter.fetch_open_orders(symbol)}
            except ExchangeError as exc:
                self.log.warning("open_orders_failed", symbol=symbol, error=str(exc))
                continue
            gone = []
            with self.db.transaction() as s:
                for order_id, client in members:
                    snapshot = open_orders.get(client)
                    if snapshot is None:
                        gone.append(order_id)
                    else:
                        self.apply_snapshot(s.get_one(Order, order_id), snapshot)
            for order_id in gone:
                self.refresh(order_id)

    def cancel(self, order_ids: Sequence[int]) -> bool:
        """Cancel orders (OCO legs as a list). True when none of them is still live or unresolved.

        ``intent`` orders are cancelled locally; unresolved ones are resolved first,
        because an order that may exist cannot be declared cancelled.
        """
        with self.db.transaction() as s:
            orders = [s.get_one(Order, order_id) for order_id in order_ids]
            for order in orders:
                if order.status is OrderStatus.INTENT:
                    self.abandon(order, "never sent")
            unresolved = [o.id for o in orders if o.status in UNRESOLVED]
        for order_id in unresolved:
            self.resolve(order_id)
        groups: dict[tuple[str, str, bool], list[int]] = defaultdict(list)
        with self.db.transaction() as s:
            for order_id in order_ids:
                order = s.get_one(Order, order_id)
                if order.status in UNRESOLVED:
                    return False
                if order.status in LIVE:
                    key = order.list_client_order_id or order.client_order_id
                    groups[(order.symbol, key, order.list_client_order_id is not None)].append(
                        order.id
                    )
        for (symbol, key, is_list), members in groups.items():
            try:
                if is_list:
                    snapshots = self.adapter.cancel_order_list(symbol, key)
                else:
                    snapshots = [self.adapter.cancel_order(symbol, key)]
            except ExchangeError as exc:
                # Not open any more (filled, expired) or no answer: read the real state.
                self.log.info("cancel_failed", key=key, error=str(exc))
                snapshots = []
            by_client = {snapshot.client_order_id: snapshot for snapshot in snapshots}
            with self.db.transaction() as s:
                related = (
                    s.scalars(select(Order).where(Order.list_client_order_id == key)).all()
                    if is_list
                    else [s.get_one(Order, members[0])]
                )
                for order in related:
                    if order.client_order_id in by_client:
                        self.apply_snapshot(order, by_client[order.client_order_id])
                untouched = [o.id for o in related if o.client_order_id not in by_client]
            for order_id in untouched:
                if order_id in members:
                    self.refresh(order_id)
        with self.db.transaction() as s:
            return not any(
                s.get_one(Order, order_id).status in (*UNRESOLVED, *LIVE) for order_id in order_ids
            )

    # ------------------------------------------------------------------ fills

    def sync_fills(self, order_id: int, *, wait: bool) -> bool:
        """Import the executions of an order. True when all of them are in.

        With ``wait``, retries for a few seconds: the trade list can lag behind
        the order status.
        """
        deadline = self.clock.now() + timedelta(seconds=self.cfg.fills_wait_seconds if wait else 0)
        delay = 0.5
        while True:
            with self.db.transaction() as s:
                order = s.get_one(Order, order_id)
                if self.missing_quantity(s, order) == 0:
                    return True
                symbol, exchange_id = order.symbol, order.exchange_order_id
            trades: list[ExecutedTrade] = []
            if exchange_id is not None:
                try:
                    trades = self.adapter.fetch_order_trades(symbol, exchange_id)
                except ExchangeError as exc:
                    self.log.warning("trades_fetch_failed", order_id=order_id, error=str(exc))
            if trades:
                prices = self._fee_prices(symbol, trades)
                with self.db.transaction() as s:
                    order = s.get_one(Order, order_id)
                    self._ingest(s, order, trades, prices)
                    if self.missing_quantity(s, order) == 0:
                        return True
            if self.clock.now() >= deadline:
                return False
            self.clock.sleep(delay)
            delay = min(delay * 2, 4.0)

    def settle(self, order_ids: Iterable[int], *, wait: bool) -> bool:
        """Import missing executions of several orders. True when none is missing any more."""
        complete = True
        for order_id in order_ids:
            complete = self.sync_fills(order_id, wait=wait) and complete
        return complete

    def orders_missing_fills(self, position_id: int | None = None) -> list[int]:
        """Orders of positions not closed (or of one position) whose executions are not all in."""
        with self.db.transaction() as s:
            query = (
                select(Order)
                .join(Position, Position.id == Order.position_id)
                .where(Order.mode == self.mode, Order.venue == self.venue)
            )
            if position_id is None:
                query = query.where(Position.status != PositionStatus.CLOSED)
            else:
                query = query.where(Order.position_id == position_id)
            orders = s.scalars(query.order_by(Order.id)).all()
            return [o.id for o in orders if self.missing_quantity(s, o) > 0]

    @staticmethod
    def missing_quantity(s: Session, order: Order) -> Decimal:
        """Executed quantity reported by the exchange but not yet imported as fills."""
        if order.filled_quantity == 0:
            return ZERO
        imported = sum(s.scalars(select(Fill.quantity).where(Fill.order_id == order.id)), ZERO)
        return max(order.filled_quantity - imported, ZERO)

    def _ingest(
        self,
        s: Session,
        order: Order,
        trades: Iterable[ExecutedTrade],
        fee_prices: Mapping[str, Decimal],
    ) -> int:
        position = s.get_one(Position, order.position_id)
        base, quote = order.symbol.split("/")
        known = set(s.scalars(select(Fill.exchange_trade_id).where(Fill.order_id == order.id)))
        added = 0
        for trade in trades:
            if trade.trade_id in known or trade.exchange_order_id != order.exchange_order_id:
                continue
            fee_quote = fee_in_quote(
                trade, base=base, quote=quote, third_asset_price=fee_prices.get(trade.fee_asset)
            )
            if fee_quote is None:
                self.log.warning("fee_not_valued", trade_id=trade.trade_id, asset=trade.fee_asset)
            s.add(
                Fill(
                    mode=self.mode,
                    venue=self.venue,
                    symbol=order.symbol,
                    order_id=order.id,
                    exchange_trade_id=trade.trade_id,
                    price=trade.price,
                    quantity=trade.quantity,
                    quote_quantity=trade.quote_quantity,
                    fee=trade.fee,
                    fee_asset=trade.fee_asset,
                    fee_quote=fee_quote,
                    is_maker=trade.is_maker,
                    filled_at=trade.ts,
                )
            )
            apply_trade(position, trade, base=base, quote=quote, fee_quote=fee_quote)
            order.fees_quote += fee_quote or ZERO
            known.add(trade.trade_id)
            added += 1
        if added:
            s.flush()
        return added

    def _fee_prices(self, symbol: str, trades: Iterable[ExecutedTrade]) -> dict[str, Decimal]:
        """Prices of commissions paid in a third asset (BNB), read before opening a transaction."""
        base, quote = symbol.split("/")
        assets = {t.fee_asset for t in trades if t.fee > 0 and t.fee_asset not in (base, quote)}
        prices: dict[str, Decimal] = {}
        for asset in sorted(assets):
            try:
                book = self.adapter.fetch_quote(f"{asset}/{quote}")
            except ExchangeError as exc:
                self.log.warning("fee_price_unavailable", asset=asset, error=str(exc))
                continue
            prices[asset] = (book.bid + book.ask) / 2
        return prices

    # ------------------------------------------------------------------ state changes

    def _mark_submitting(self, order: Order) -> None:
        order.status = OrderStatus.SUBMITTING
        order.attempts += 1
        order.submitted_at = self.clock.now()

    def _store_rejection(self, order_ids: Iterable[int], exc: OrderRejected) -> None:
        with self.db.transaction() as s:
            for order_id in order_ids:
                order = s.get_one(Order, order_id)
                order.status = OrderStatus.REJECTED
                order.completed_at = self.clock.now()
                order.last_error_code = None if exc.code is None else str(exc.code)
                order.last_error = f"{exc.reason.value}: {exc}"[:_ERROR_LENGTH]
                self._order_event(s, "order_rejected", order, {"reason": exc.reason.value})

    def _store_unknown(self, order_ids: Iterable[int], exc: ExchangeError) -> None:
        with self.db.transaction() as s:
            for order_id in order_ids:
                order = s.get_one(Order, order_id)
                order.status = OrderStatus.UNKNOWN
                order.last_error = f"{type(exc).__name__}: {exc}"[:_ERROR_LENGTH]
                self._order_event(s, "order_unknown", order, {"error": type(exc).__name__})

    def _store_not_found(self, s: Session, order: Order) -> None:
        order.status = OrderStatus.NOT_FOUND
        order.completed_at = self.clock.now()
        order.last_error = "not found on the exchange after the grace period"
        self._order_event(s, "order_not_found", order, {})

    def _lookup_failed(self, order_id: int, exc: ExchangeError, *, alert: bool) -> None:
        with self.db.transaction() as s:
            order = s.get_one(Order, order_id)
            order.last_checked_at = self.clock.now()
            order.last_error = f"lookup failed: {exc}"[:_ERROR_LENGTH]
            if alert:
                notify(
                    s,
                    priority=Priority.WARNING,
                    kind="order",
                    body=messages.order_unknown(self.mode, order.symbol, order.client_order_id),
                    now=self.clock.now(),
                    throttle_key=f"unknown:{order.client_order_id}",
                )

    def _order_event(
        self, s: Session, event_type: str, order: Order, data: dict[str, object]
    ) -> None:
        record_event(
            s,
            actor=ACTOR,
            event_type=event_type,
            mode=self.mode,
            entity_type="order",
            entity_id=order.client_order_id,
            data={"symbol": order.symbol, "role": order.role.value, **data},
            ts=self.clock.now(),
        )
