"""In-memory exchange that behaves like Binance spot for the orders the bot uses.

Used by the tests and, wrapped with live prices, by paper trading. What it
reproduces:

- LIMIT IOC and MARKET orders filled against the best bid/ask, fully, partially
  (limited liquidity) or not at all; commission in the received asset;
- resting STOP_LOSS, STOP_LOSS_LIMIT and LIMIT_MAKER sell orders, and OCO lists
  that lock the quantity once; when one leg executes, even partially, the other
  leg expires (Binance behaviour);
- balance checks and locks, symbol filters, duplicate client ids among open
  orders, "stop would trigger immediately" and "limit maker would take";
- fault injection: errors before or after an operation takes effect (the
  "order sent, response lost" case), orders invisible to lookups for a while
  (eventual consistency), trades reported late.
"""

from __future__ import annotations

import itertools
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, TypeVar

from ksb.core.enums import OrderSide, OrderStatus, OrderType, Timeframe, TimeInForce
from ksb.core.numbers import is_multiple_of
from ksb.core.timeutil import Clock
from ksb.execution.adapters.base import (
    MAX_CANDLES,
    Balance,
    BrokerAdapter,
    Candle,
    ExchangeError,
    ExecutedTrade,
    OcoRequest,
    OrderNotFound,
    OrderRejected,
    OrderRequest,
    OrderSnapshot,
    Quote,
    RejectReason,
    SymbolRules,
)

T = TypeVar("T")
ZERO = Decimal(0)
FEE_QUANTUM = Decimal("1e-8")
ACTIVE = (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)


@dataclass
class SimOrder:
    client_order_id: str
    exchange_order_id: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    quantity: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    time_in_force: TimeInForce | None
    status: OrderStatus
    created: datetime
    updated: datetime
    filled: Decimal = ZERO
    cum_quote: Decimal = ZERO
    list_client_order_id: str | None = None
    exchange_list_id: str | None = None
    locked: Decimal = ZERO  # base or quote locked by this single order (not by an OCO list)
    triggered: bool = False
    trades: list[ExecutedTrade] = field(default_factory=list)

    @property
    def remaining(self) -> Decimal:
        return self.quantity - self.filled


@dataclass
class _Fault:
    error: ExchangeError
    after: bool
    remaining: int


class SimExchange(BrokerAdapter):
    """Deterministic simulated exchange. Time comes from the injected clock."""

    def __init__(self, clock: Clock, *, fee_rate: Decimal = Decimal("0.001"), venue: str = "sim"):
        self.clock = clock
        self.venue = venue
        self.fee_rate = fee_rate
        self.rules: dict[str, SymbolRules] = {}
        self.quotes: dict[str, tuple[Decimal, Decimal]] = {}
        self.free: dict[str, Decimal] = defaultdict(lambda: ZERO)
        self.locked: dict[str, Decimal] = defaultdict(lambda: ZERO)
        self.orders: list[SimOrder] = []
        self.list_locks: dict[str, Decimal] = {}  # OCO list id -> base locked once for both legs
        self.taker_liquidity: dict[
            str, Decimal
        ] = {}  # max base per taker order; absent = unlimited
        self.maker_liquidity: dict[
            str, Decimal
        ] = {}  # max base per resting fill; absent = unlimited
        self.stop_slippage: dict[str, Decimal] = {}  # stop-market fills this fraction below the bid
        self.candles: dict[tuple[str, Timeframe], list[Candle]] = {}
        self.calls: list[str] = []
        self._faults: dict[str, deque[_Fault]] = defaultdict(deque)
        self._hide_next: deque[int] = deque()
        self._hidden: dict[str, int] = {}
        self._late_trades_next: deque[int] = deque()
        self._late_trades: dict[str, int] = {}
        self._order_ids = itertools.count(1)
        self._trade_ids = itertools.count(1)
        self._list_ids = itertools.count(1)

    # ------------------------------------------------------------------ test controls

    def add_symbol(self, rules: SymbolRules, *, bid: Decimal, ask: Decimal) -> None:
        self.rules[rules.symbol] = rules
        self.quotes[rules.symbol] = (bid, ask)

    def set_balance(self, asset: str, free: Decimal) -> None:
        self.free[asset] = free

    def set_candles(self, symbol: str, timeframe: Timeframe, candles: Sequence[Candle]) -> None:
        """The bars ``fetch_candles`` serves: only those closed by the clock's time are returned."""
        self.candles[(symbol, timeframe)] = sorted(candles, key=lambda c: c.open_time)

    def set_quote(self, symbol: str, bid: Decimal, ask: Decimal | None = None) -> None:
        """Move the market. Resting stops and take-profits react immediately."""
        self.quotes[symbol] = (bid, ask if ask is not None else bid)
        self._process_resting(symbol)

    def fail_next(
        self, operation: str, error: ExchangeError, *, after: bool = False, times: int = 1
    ) -> None:
        """Make the next ``times`` calls of ``operation`` raise ``error``.

        With ``after=True`` the operation takes effect first: the order exists
        but the caller never learns it (lost response).
        Operations: place, oco, fetch, cancel, cancel_list, open_orders, trades,
        quote, balances, rules, candles.
        """
        self._faults[operation].append(_Fault(error, after, times))

    def clear_faults(self) -> None:
        """Drop every injected fault that has not fired yet."""
        self._faults.clear()

    def hide_next_order(self, lookups: int) -> None:
        """The next order placed is invisible to ``fetch_order`` for ``lookups`` calls."""
        self._hide_next.append(lookups)

    def delay_trades_of_next_order(self, calls: int) -> None:
        """``fetch_order_trades`` returns nothing for the next order during ``calls`` calls."""
        self._late_trades_next.append(calls)

    def order(self, client_order_id: str) -> SimOrder:
        found = self._find(client_order_id)
        if found is None:
            raise KeyError(client_order_id)
        return found

    def open_orders_of(self, symbol: str) -> list[SimOrder]:
        return [o for o in self.orders if o.symbol == symbol and o.status in ACTIVE]

    def cancel_externally(self, client_order_id: str) -> None:
        """Somebody cancels the order by hand (app, website)."""
        self._cancel(self.order(client_order_id))

    def place_foreign_order(self, request: OrderRequest) -> None:
        """An order not created by the bot (manual trading on the same account)."""
        self._place(request)

    def count(self, operation: str) -> int:
        return self.calls.count(operation)

    # ------------------------------------------------------------------ BrokerAdapter

    def load_rules(self, symbols: Sequence[str]) -> dict[str, SymbolRules]:
        return self._run("rules", lambda: {s: self.rules[s] for s in symbols if s in self.rules})

    def fetch_quote(self, symbol: str) -> Quote:
        def action() -> Quote:
            bid, ask = self.quotes[symbol]
            return Quote(symbol=symbol, bid=bid, ask=ask, ts=self.clock.now())

        return self._run("quote", action)

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]:
        def action() -> list[Candle]:
            closed_by = self.clock.now() - timedelta(seconds=timeframe.seconds)
            series = self.candles.get((symbol, timeframe), [])
            bars = [c for c in series if c.open_time <= closed_by]
            if start is not None:
                return [c for c in bars if c.open_time >= start][:limit]
            return bars[-limit:]

        return self._run("candles", action)

    def fetch_balances(self) -> dict[str, Balance]:
        def action() -> dict[str, Balance]:
            assets = set(self.free) | set(self.locked)
            return {
                a: Balance(a, self.free[a], self.locked[a])
                for a in sorted(assets)
                if self.free[a] or self.locked[a]
            }

        return self._run("balances", action)

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        return self._run("place", lambda: self._snapshot(self._place(request), with_trades=True))

    def place_oco(self, request: OcoRequest) -> tuple[OrderSnapshot, OrderSnapshot]:
        def action() -> tuple[OrderSnapshot, OrderSnapshot]:
            target, stop = self._place_oco(request)
            return self._snapshot(target), self._snapshot(stop)

        return self._run("oco", action)

    def fetch_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        def action() -> OrderSnapshot:
            order = self._find(client_order_id)
            if order is None or order.symbol != symbol:
                raise OrderNotFound("Order does not exist.")
            hidden = self._hidden.get(client_order_id, 0)
            if hidden > 0:
                self._hidden[client_order_id] = hidden - 1
                raise OrderNotFound("Order does not exist.")
            return self._snapshot(order)

        return self._run("fetch", action)

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        def action() -> OrderSnapshot:
            order = self._find(client_order_id)
            if order is None or order.symbol != symbol or order.status not in ACTIVE:
                raise OrderNotFound("Unknown order sent.")
            self._cancel(order)
            return self._snapshot(order)

        return self._run("cancel", action)

    def cancel_order_list(self, symbol: str, list_client_order_id: str) -> list[OrderSnapshot]:
        def action() -> list[OrderSnapshot]:
            legs = [
                o
                for o in self.orders
                if o.list_client_order_id == list_client_order_id and o.symbol == symbol
            ]
            active = [o for o in legs if o.status in ACTIVE]
            if not active:
                raise OrderNotFound("Unknown order sent.")
            self._cancel(active[0])
            return [self._snapshot(o) for o in legs]

        return self._run("cancel_list", action)

    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]:
        return self._run(
            "open_orders",
            lambda: [
                self._snapshot(o)
                for o in self.orders
                if o.status in ACTIVE and (symbol is None or o.symbol == symbol)
            ],
        )

    def fetch_order_trades(self, symbol: str, exchange_order_id: str) -> list[ExecutedTrade]:
        def action() -> list[ExecutedTrade]:
            late = self._late_trades.get(exchange_order_id, 0)
            if late > 0:
                self._late_trades[exchange_order_id] = late - 1
                return []
            for order in self.orders:
                if order.exchange_order_id == exchange_order_id and order.symbol == symbol:
                    return list(order.trades)
            return []

        return self._run("trades", action)

    # ------------------------------------------------------------------ internals

    def _run(self, operation: str, action: Callable[[], T]) -> T:
        self.calls.append(operation)
        fault = self._next_fault(operation)
        if fault is not None and not fault.after:
            raise fault.error
        result = action()
        if fault is not None:
            raise fault.error
        return result

    def _next_fault(self, operation: str) -> _Fault | None:
        queue = self._faults.get(operation)
        if not queue:
            return None
        fault = queue[0]
        fault.remaining -= 1
        if fault.remaining <= 0:
            queue.popleft()
        return fault

    def _find(self, client_order_id: str) -> SimOrder | None:
        for order in reversed(self.orders):
            if order.client_order_id == client_order_id:
                return order
        return None

    def _reject(self, message: str, reason: RejectReason, code: int = -2010) -> OrderRejected:
        return OrderRejected(message, reason=reason, code=code)

    def _check_new_id(self, client_order_id: str) -> None:
        existing = self._find(client_order_id)
        if existing is not None and existing.status in ACTIVE:
            raise self._reject("Duplicate order sent.", RejectReason.OTHER)

    def _check_lot(self, rules: SymbolRules, quantity: Decimal, *, market: bool) -> None:
        step = rules.market_step_size if market and rules.market_step_size else rules.step_size
        low = rules.market_min_qty if market and rules.market_min_qty else rules.min_qty
        high = rules.market_max_qty if market and rules.market_max_qty else rules.max_qty
        if quantity <= 0 or not is_multiple_of(quantity, step) or not low <= quantity <= high:
            raise self._reject("Filter failure: LOT_SIZE", RejectReason.FILTER, -1013)

    def _check_price(self, rules: SymbolRules, price: Decimal | None) -> None:
        if price is not None and (price <= 0 or not is_multiple_of(price, rules.tick_size)):
            raise self._reject("Filter failure: PRICE_FILTER", RejectReason.FILTER, -1013)

    def _check_notional(self, rules: SymbolRules, value: Decimal) -> None:
        if value < rules.min_notional:
            raise self._reject("Filter failure: NOTIONAL", RejectReason.FILTER, -1013)

    def _new_order(self, request: OrderRequest, status: OrderStatus) -> SimOrder:
        now = self.clock.now()
        order = SimOrder(
            client_order_id=request.client_order_id,
            exchange_order_id=str(next(self._order_ids)),
            symbol=request.symbol,
            side=request.side,
            order_type=request.order_type,
            quantity=request.quantity,
            price=request.price,
            stop_price=request.stop_price,
            time_in_force=request.time_in_force,
            status=status,
            created=now,
            updated=now,
        )
        self.orders.append(order)
        if self._hide_next:
            self._hidden[order.client_order_id] = self._hide_next.popleft()
        if self._late_trades_next:
            self._late_trades[order.exchange_order_id] = self._late_trades_next.popleft()
        return order

    def _place(self, request: OrderRequest) -> SimOrder:
        rules = self.rules.get(request.symbol)
        if rules is None or not rules.trading:
            raise self._reject("Invalid symbol.", RejectReason.OTHER, -1121)
        self._check_new_id(request.client_order_id)
        bid, ask = self.quotes[request.symbol]
        base, quote = rules.base, rules.quote
        kind = request.order_type
        if kind is OrderType.MARKET:
            self._check_lot(rules, request.quantity, market=True)
            reference = ask if request.side is OrderSide.BUY else bid
            if rules.apply_min_notional_to_market:
                self._check_notional(rules, reference * request.quantity)
            self._check_taker_balance(request, reference, base, quote)
            order = self._new_order(request, OrderStatus.OPEN)
            self._take(order, rules)
            return order
        if kind is OrderType.LIMIT:
            if request.time_in_force is not TimeInForce.IOC or request.price is None:
                raise ValueError("the simulator supports LIMIT orders with IOC only")
            self._check_lot(rules, request.quantity, market=False)
            self._check_price(rules, request.price)
            self._check_notional(rules, request.price * request.quantity)
            self._check_taker_balance(request, request.price, base, quote)
            order = self._new_order(request, OrderStatus.OPEN)
            self._take(order, rules)
            return order
        if request.side is not OrderSide.SELL:
            raise ValueError("the simulator supports resting orders on the sell side only")
        self._check_lot(rules, request.quantity, market=False)
        if kind in (OrderType.STOP_LOSS, OrderType.STOP_LOSS_LIMIT):
            if request.stop_price is None:
                raise ValueError("stop orders need a stop price")
            self._check_price(rules, request.stop_price)
            self._check_price(rules, request.price)
            self._check_notional(rules, request.stop_price * request.quantity)
            if bid <= request.stop_price:
                raise self._reject(
                    "Order would trigger immediately.", RejectReason.WOULD_TRIGGER_IMMEDIATELY
                )
        elif kind is OrderType.LIMIT_MAKER:
            if request.price is None:
                raise ValueError("limit maker orders need a price")
            self._check_price(rules, request.price)
            self._check_notional(rules, request.price * request.quantity)
            if request.price <= bid:
                raise self._reject(
                    "Order would immediately match and take.", RejectReason.WOULD_MATCH_IMMEDIATELY
                )
        else:
            raise ValueError(f"unsupported order type {kind}")
        self._lock(base, request.quantity)
        order = self._new_order(request, OrderStatus.OPEN)
        order.locked = request.quantity
        return order

    def _place_oco(self, request: OcoRequest) -> tuple[SimOrder, SimOrder]:
        rules = self.rules.get(request.symbol)
        if rules is None or not rules.trading:
            raise self._reject("Invalid symbol.", RejectReason.OTHER, -1121)
        if not rules.oco_allowed:
            raise self._reject("OCO orders are not supported for this symbol.", RejectReason.OTHER)
        for client_id in (
            request.list_client_order_id,
            request.take_profit_client_order_id,
            request.stop_client_order_id,
        ):
            self._check_new_id(client_id)
        if any(
            o.list_client_order_id == request.list_client_order_id and o.status in ACTIVE
            for o in self.orders
        ):
            raise self._reject("Duplicate order sent.", RejectReason.OTHER)
        bid, _ask = self.quotes[request.symbol]
        self._check_lot(rules, request.quantity, market=False)
        for price in (request.take_profit_price, request.stop_price, request.stop_limit_price):
            self._check_price(rules, price)
        self._check_notional(rules, request.stop_price * request.quantity)
        if request.take_profit_price <= bid:
            raise self._reject(
                "Order would immediately match and take.", RejectReason.WOULD_MATCH_IMMEDIATELY
            )
        if bid <= request.stop_price:
            raise self._reject(
                "Order would trigger immediately.", RejectReason.WOULD_TRIGGER_IMMEDIATELY
            )
        self._lock(rules.base, request.quantity)
        list_id = str(next(self._list_ids))
        self.list_locks[request.list_client_order_id] = request.quantity
        target = self._new_order(
            OrderRequest(
                client_order_id=request.take_profit_client_order_id,
                symbol=request.symbol,
                side=OrderSide.SELL,
                order_type=OrderType.LIMIT_MAKER,
                quantity=request.quantity,
                price=request.take_profit_price,
            ),
            OrderStatus.OPEN,
        )
        stop_type = (
            OrderType.STOP_LOSS if request.stop_limit_price is None else OrderType.STOP_LOSS_LIMIT
        )
        stop = self._new_order(
            OrderRequest(
                client_order_id=request.stop_client_order_id,
                symbol=request.symbol,
                side=OrderSide.SELL,
                order_type=stop_type,
                quantity=request.quantity,
                price=request.stop_limit_price,
                stop_price=request.stop_price,
                time_in_force=None if request.stop_limit_price is None else TimeInForce.GTC,
            ),
            OrderStatus.OPEN,
        )
        for leg in (target, stop):
            leg.list_client_order_id = request.list_client_order_id
            leg.exchange_list_id = list_id
        return target, stop

    def _check_taker_balance(
        self, request: OrderRequest, price: Decimal, base: str, quote: str
    ) -> None:
        if request.side is OrderSide.BUY:
            needed, asset = request.quantity * price, quote
        else:
            needed, asset = request.quantity, base
        if self.free[asset] < needed:
            raise self._reject(
                "Account has insufficient balance for requested action.",
                RejectReason.INSUFFICIENT_BALANCE,
            )

    def _lock(self, asset: str, amount: Decimal) -> None:
        if self.free[asset] < amount:
            raise self._reject(
                "Account has insufficient balance for requested action.",
                RejectReason.INSUFFICIENT_BALANCE,
            )
        self.free[asset] -= amount
        self.locked[asset] += amount

    def _release(self, asset: str, amount: Decimal) -> None:
        if amount > 0:
            self.locked[asset] -= amount
            self.free[asset] += amount

    def _take(self, order: SimOrder, rules: SymbolRules) -> None:
        """Execute a taker order (IOC limit or market) immediately; the rest expires."""
        bid, ask = self.quotes[order.symbol]
        price = ask if order.side is OrderSide.BUY else bid
        crosses = order.price is None or (
            order.price >= ask if order.side is OrderSide.BUY else order.price <= bid
        )
        quantity = ZERO
        if crosses:
            quantity = min(order.quantity, self.taker_liquidity.get(order.symbol, order.quantity))
        if quantity > 0:
            self._fill(order, rules, quantity, price, is_maker=False, from_locked=False)
        order.status = OrderStatus.FILLED if order.filled == order.quantity else OrderStatus.EXPIRED
        order.updated = self.clock.now()

    def _fill(
        self,
        order: SimOrder,
        rules: SymbolRules,
        quantity: Decimal,
        price: Decimal,
        *,
        is_maker: bool,
        from_locked: bool,
    ) -> None:
        quote_quantity = quantity * price
        base, quote = rules.base, rules.quote
        if order.side is OrderSide.BUY:
            fee = (quantity * self.fee_rate).quantize(FEE_QUANTUM, rounding=ROUND_HALF_UP)
            fee_asset = base
            self.free[quote] -= quote_quantity
            self.free[base] += quantity - fee
        else:
            fee = (quote_quantity * self.fee_rate).quantize(FEE_QUANTUM, rounding=ROUND_HALF_UP)
            fee_asset = quote
            if from_locked:
                self.locked[base] -= quantity
            else:
                self.free[base] -= quantity
            self.free[quote] += quote_quantity - fee
        order.filled += quantity
        order.cum_quote += quote_quantity
        order.updated = self.clock.now()
        order.trades.append(
            ExecutedTrade(
                trade_id=str(next(self._trade_ids)),
                exchange_order_id=order.exchange_order_id,
                symbol=order.symbol,
                side=order.side,
                price=price,
                quantity=quantity,
                quote_quantity=quote_quantity,
                fee=fee,
                fee_asset=fee_asset,
                is_maker=is_maker,
                ts=self.clock.now(),
            )
        )

    def _process_resting(self, symbol: str) -> None:
        bid, _ask = self.quotes[symbol]
        rules = self.rules[symbol]
        for order in list(self.orders):
            if order.symbol != symbol or order.status not in ACTIVE:
                continue
            if order.order_type is OrderType.STOP_LOSS and order.stop_price is not None:
                if bid <= order.stop_price:
                    slip = self.stop_slippage.get(symbol, ZERO)
                    self._execute_resting(
                        order, rules, order.remaining, bid * (1 - slip), maker=False
                    )
            elif order.order_type is OrderType.STOP_LOSS_LIMIT and order.stop_price is not None:
                if bid <= order.stop_price:
                    order.triggered = True
                if order.triggered and order.price is not None and bid >= order.price:
                    self._execute_resting(order, rules, order.remaining, bid, maker=False)
            elif (
                order.order_type is OrderType.LIMIT_MAKER
                and order.price is not None
                and bid >= order.price
            ):
                quantity = min(order.remaining, self.maker_liquidity.get(symbol, order.remaining))
                self._execute_resting(order, rules, quantity, order.price, maker=True)

    def _execute_resting(
        self, order: SimOrder, rules: SymbolRules, quantity: Decimal, price: Decimal, *, maker: bool
    ) -> None:
        if quantity <= 0:
            return
        self._fill(order, rules, quantity, price, is_maker=maker, from_locked=True)
        order.status = OrderStatus.FILLED if order.remaining == 0 else OrderStatus.PARTIALLY_FILLED
        if order.list_client_order_id is not None:
            list_id = order.list_client_order_id
            self.list_locks[list_id] = order.remaining
            for other in self.orders:
                if (
                    other.list_client_order_id == list_id
                    and other is not order
                    and other.status in ACTIVE
                ):
                    other.status = (
                        OrderStatus.EXPIRED
                    )  # Binance: one leg executes, the other leg expires
                    other.updated = self.clock.now()
            if order.remaining == 0:
                self.list_locks[list_id] = ZERO
        else:
            order.locked -= quantity

    def _cancel(self, order: SimOrder) -> None:
        rules = self.rules[order.symbol]
        now = self.clock.now()
        if order.list_client_order_id is not None:
            list_id = order.list_client_order_id
            for leg in self.orders:
                if leg.list_client_order_id == list_id and leg.status in ACTIVE:
                    leg.status = OrderStatus.CANCELED
                    leg.updated = now
            self._release(rules.base, self.list_locks.pop(list_id, ZERO))
            return
        order.status = OrderStatus.CANCELED
        order.updated = now
        self._release(rules.base, order.locked)
        order.locked = ZERO

    def _snapshot(self, order: SimOrder, *, with_trades: bool = False) -> OrderSnapshot:
        return OrderSnapshot(
            client_order_id=order.client_order_id,
            exchange_order_id=order.exchange_order_id,
            symbol=order.symbol,
            side=order.side,
            order_type=order.order_type,
            status=order.status,
            quantity=order.quantity,
            filled_quantity=order.filled,
            cumulative_quote=order.cum_quote,
            price=order.price,
            stop_price=order.stop_price,
            list_client_order_id=order.list_client_order_id,
            exchange_list_id=order.exchange_list_id,
            ts=order.updated,
            trades=tuple(order.trades) if with_trades else (),
        )

    # ------------------------------------------------------------------ persistence (paper)

    def to_state(self) -> dict[str, Any]:
        """Serializable state, so paper trading survives restarts."""
        order, trade = next(self._order_ids), next(self._trade_ids)
        order_list = next(self._list_ids)
        # next() consumed the values: restart the counters there, so saving changes nothing.
        self._order_ids = itertools.count(order)
        self._trade_ids = itertools.count(trade)
        self._list_ids = itertools.count(order_list)
        return {
            "free": {k: str(v) for k, v in self.free.items() if v},
            "locked": {k: str(v) for k, v in self.locked.items() if v},
            "list_locks": {k: str(v) for k, v in self.list_locks.items()},
            "orders": [_order_to_dict(o) for o in self.orders],
            "counters": {"order": order, "trade": trade, "list": order_list},
        }

    def load_state(self, state: dict[str, Any]) -> None:
        self.free = defaultdict(lambda: ZERO, {k: Decimal(v) for k, v in state["free"].items()})
        self.locked = defaultdict(lambda: ZERO, {k: Decimal(v) for k, v in state["locked"].items()})
        self.list_locks = {k: Decimal(v) for k, v in state["list_locks"].items()}
        self.orders = [_order_from_dict(o) for o in state["orders"]]
        counters = state["counters"]
        self._order_ids = itertools.count(int(counters["order"]))
        self._trade_ids = itertools.count(int(counters["trade"]))
        self._list_ids = itertools.count(int(counters["list"]))


def _dec(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _order_to_dict(order: SimOrder) -> dict[str, Any]:
    return {
        "client_order_id": order.client_order_id,
        "exchange_order_id": order.exchange_order_id,
        "symbol": order.symbol,
        "side": order.side.value,
        "order_type": order.order_type.value,
        "quantity": str(order.quantity),
        "price": _dec(order.price),
        "stop_price": _dec(order.stop_price),
        "time_in_force": None if order.time_in_force is None else order.time_in_force.value,
        "status": order.status.value,
        "created": order.created.isoformat(),
        "updated": order.updated.isoformat(),
        "filled": str(order.filled),
        "cum_quote": str(order.cum_quote),
        "list_client_order_id": order.list_client_order_id,
        "exchange_list_id": order.exchange_list_id,
        "locked": str(order.locked),
        "triggered": order.triggered,
        "trades": [
            {
                "trade_id": t.trade_id,
                "price": str(t.price),
                "quantity": str(t.quantity),
                "quote_quantity": str(t.quote_quantity),
                "fee": str(t.fee),
                "fee_asset": t.fee_asset,
                "is_maker": t.is_maker,
                "ts": t.ts.isoformat(),
            }
            for t in order.trades
        ],
    }


def _order_from_dict(data: dict[str, Any]) -> SimOrder:
    def dec(value: str | None) -> Decimal | None:
        return None if value is None else Decimal(value)

    order = SimOrder(
        client_order_id=data["client_order_id"],
        exchange_order_id=data["exchange_order_id"],
        symbol=data["symbol"],
        side=OrderSide(data["side"]),
        order_type=OrderType(data["order_type"]),
        quantity=Decimal(data["quantity"]),
        price=dec(data["price"]),
        stop_price=dec(data["stop_price"]),
        time_in_force=None if data["time_in_force"] is None else TimeInForce(data["time_in_force"]),
        status=OrderStatus(data["status"]),
        created=datetime.fromisoformat(data["created"]),
        updated=datetime.fromisoformat(data["updated"]),
        filled=Decimal(data["filled"]),
        cum_quote=Decimal(data["cum_quote"]),
        list_client_order_id=data["list_client_order_id"],
        exchange_list_id=data["exchange_list_id"],
        locked=Decimal(data["locked"]),
        triggered=data["triggered"],
    )
    order.trades = [
        ExecutedTrade(
            trade_id=t["trade_id"],
            exchange_order_id=order.exchange_order_id,
            symbol=order.symbol,
            side=order.side,
            price=Decimal(t["price"]),
            quantity=Decimal(t["quantity"]),
            quote_quantity=Decimal(t["quote_quantity"]),
            fee=Decimal(t["fee"]),
            fee_asset=t["fee_asset"],
            is_maker=t["is_maker"],
            ts=datetime.fromisoformat(t["ts"]),
        )
        for t in data["trades"]
    ]
    return order
