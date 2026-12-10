"""Binance spot through CCXT, on the testnet or on the real exchange.

The adapter calls Binance's REST endpoints through CCXT's raw methods
(``privatePostOrder`` and the like), not through its unified ones: the bot
relies on Binance's exact semantics (client order ids, LIMIT IOC, STOP_LOSS,
the order-list OCO, fills in the response), which the unified layer reshapes.
CCXT still signs the requests, spaces them out (``enableRateLimit``) and knows
the testnet URLs.

Failures are translated here, from the HTTP status and Binance's error code,
into the exceptions of ``base``; CCXT's own translation is bypassed:

- an order without a certain answer (timeout, network error, 5xx, "execution
  status unknown") raises ``OrderOutcomeUnknown`` and is never sent again here;
- reads (GET) are tried up to three times, with exponential backoff and jitter;
- 429 and 418 pass ``Retry-After`` on to the circuit breaker; -1021 (timestamp
  outside the window) resyncs the clock offset, and only reads are repeated.

Messages carry the HTTP status, Binance's code and its short text: never URLs
(their query strings hold signatures), keys or request bodies.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar

import ccxt

from ksb.core.enums import OrderSide, OrderStatus, OrderType, Timeframe
from ksb.core.ids import IdRole, order_list_id, parse_client_order_id
from ksb.core.numbers import canonical, canonical_str
from ksb.core.timeutil import Clock
from ksb.execution.adapters.base import (
    MAX_CANDLES,
    Balance,
    BrokerAdapter,
    Candle,
    ExchangeError,
    ExchangeUnavailable,
    ExecutedTrade,
    IpBanned,
    OcoRequest,
    OrderNotFound,
    OrderOutcomeUnknown,
    OrderRejected,
    OrderRequest,
    OrderSnapshot,
    Quote,
    RateLimited,
    RejectReason,
    SymbolRules,
)
from ksb.observability.logging import get_logger

T = TypeVar("T")
log = get_logger("binance")

VENUE = "binance"
TIMEOUT_SECONDS = 10.0  # defaults of settings.execution
RECV_WINDOW_MS = 5_000
READ_ATTEMPTS = 3
BACKOFF_SECONDS = 0.5
CLOCK_WARNING_MS = 1_000
MAX_MESSAGE = 200
#: Binance's host for public market data only: prices and rules for paper trading, no keys.
MARKET_DATA_URL = "https://data-api.binance.vision/api/v3"

# Binance error codes.
INVALID_TIMESTAMP = -1021
INVALID_SYMBOL = -1121
BAD_PRECISION = -1111
CANCEL_REJECTED = -2011
NO_SUCH_ORDER = -2013
ORDER_ARCHIVED = -2026
#: The request may have been processed: for an order, the outcome is unknown.
OUTCOME_UNKNOWN_CODES = frozenset({-1000, -1001, -1006, -1007, -1008})
RATE_LIMIT_CODES = frozenset({-1003, -1015})
AUTH_CODES = frozenset({-1002, -1022, -2014, -2015})
#: Statuses that are a definite refusal even without a JSON body.
DEFINITE_STATUSES = frozenset({401, 403, 429, 451})
ACCOUNT_REFUSALS = ("not permitted", "restricted", "disabled on this account", "may not place")
PARSE_ERRORS = (KeyError, IndexError, AttributeError, ValueError, TypeError, ArithmeticError)

_STATUSES = {
    "NEW": OrderStatus.OPEN,
    "PENDING_NEW": OrderStatus.OPEN,
    "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
    "FILLED": OrderStatus.FILLED,
    "PENDING_CANCEL": OrderStatus.OPEN,
    "CANCELED": OrderStatus.CANCELED,
    "REJECTED": OrderStatus.REJECTED,
    "EXPIRED": OrderStatus.EXPIRED,
    "EXPIRED_IN_MATCH": OrderStatus.EXPIRED,
}
_PRICED = frozenset(
    {OrderType.LIMIT, OrderType.LIMIT_MAKER, OrderType.STOP_LOSS_LIMIT, OrderType.TAKE_PROFIT_LIMIT}
)
_TRIGGERED = frozenset(
    {
        OrderType.STOP_LOSS,
        OrderType.STOP_LOSS_LIMIT,
        OrderType.TAKE_PROFIT,
        OrderType.TAKE_PROFIT_LIMIT,
    }
)
_TIMED = frozenset({OrderType.LIMIT, OrderType.STOP_LOSS_LIMIT, OrderType.TAKE_PROFIT_LIMIT})


class _Reply(Exception):
    """An error answer from Binance: HTTP status, Binance's code and message, Retry-After."""

    def __init__(
        self, status: int, code: int | None, message: str, retry_after: float | None
    ) -> None:
        self.status = status
        self.code = code
        self.message = message[:MAX_MESSAGE]
        self.retry_after = retry_after
        super().__init__(self.text)

    @property
    def text(self) -> str:
        code = "" if self.code is None else f" {self.code}"
        detail = f": {self.message}" if self.message else ""
        return f"Binance HTTP {self.status}{code}{detail}"


class _NoAnswer(Exception):
    """No answer at all: timeout, network or TLS error."""


class _Missing(Exception):
    """Binance states that the order (or the symbol) does not exist."""


class _BinanceClient(ccxt.binance):  # type: ignore[misc]
    """CCXT's Binance client, with its error translation replaced by ``_Reply``."""

    def handle_errors(
        self,
        code: int | None,
        reason: str,
        url: str,
        method: str,
        headers: Any,
        body: str,
        response: Any,
        request_headers: Any,
        request_body: Any,
    ) -> None:
        if code is None or code < 400:
            return None
        error, message = None, reason or ""
        if isinstance(response, dict):
            error = _int_or_none(response.get("code"))
            message = str(response.get("msg") or message)
        retry_after = _float_or_none(headers.get("Retry-After") if headers is not None else None)
        raise _Reply(int(code), error, message, retry_after)


class BinanceAdapter(BrokerAdapter):
    """Binance spot. With ``testnet=True`` every request goes to testnet.binance.vision."""

    def __init__(
        self,
        *,
        api_key: str | None,
        api_secret: str | None,
        testnet: bool,
        quote_asset: str,
        clock: Clock,
        timeout_seconds: float = TIMEOUT_SECONDS,
        recv_window_ms: int = RECV_WINDOW_MS,
        client: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.venue = VENUE
        self.testnet = testnet
        self.quote_asset = quote_asset
        self.clock = clock
        self._sleep = sleep
        self._has_keys = bool(api_key and api_secret)
        self._synced = False
        self._symbols: dict[str, str] = {}  # Binance id -> unified symbol, from the rules
        if client is None:
            client = _BinanceClient(
                {
                    "apiKey": api_key or "",
                    "secret": api_secret or "",
                    "enableRateLimit": True,
                    "timeout": int(timeout_seconds * 1000),
                }
            )
            # Binance refuses a signed request that arrives later than this: an order held
            # up in the network is rejected instead of executed late.
            client.options["recvWindow"] = recv_window_ms
            if testnet:
                client.set_sandbox_mode(True)
        self._client = client

    @classmethod
    def market_data(
        cls,
        *,
        quote_asset: str,
        clock: Clock,
        timeout_seconds: float = TIMEOUT_SECONDS,
        client: Any | None = None,
        testnet: bool = False,
    ) -> BinanceAdapter:
        """Rules and prices without keys: of the real exchange (paper trading), or of the
        testnet with ``testnet``."""
        adapter = cls(
            api_key=None,
            api_secret=None,
            testnet=testnet,
            quote_asset=quote_asset,
            clock=clock,
            timeout_seconds=timeout_seconds,
            client=client,
        )
        if client is None and not testnet:
            adapter._client.urls["api"]["public"] = MARKET_DATA_URL
        return adapter

    # ------------------------------------------------------------------ public data

    def load_rules(self, symbols: Sequence[str]) -> dict[str, SymbolRules]:
        ids = sorted({_market_id(s) for s in symbols})
        if not ids:
            return {}
        try:
            entries = self._exchange_info({"symbols": json.dumps(ids, separators=(",", ":"))})
        except _Missing:
            # One unknown symbol fails the whole request: ask for each one.
            entries = []
            for market_id in ids:
                try:
                    entries.extend(self._exchange_info({"symbol": market_id}))
                except _Missing:
                    log.warning("binance_unknown_symbol", symbol=market_id)
        rules: dict[str, SymbolRules] = {}
        for entry in entries:
            try:
                rule = _rules(entry)
            except PARSE_ERRORS as exc:
                log.warning(
                    "binance_rules_unreadable",
                    symbol=str(entry.get("symbol")),
                    error=type(exc).__name__,
                )
                continue
            self._symbols[_market_id(rule.symbol)] = rule.symbol
            rules[rule.symbol] = rule
        return rules

    def fetch_quote(self, symbol: str) -> Quote:
        market_id = _market_id(symbol)
        data = self._read(lambda: self._client.publicGetTickerBookTicker({"symbol": market_id}))
        bid, ask = _parsed(lambda: (_dec(data["bidPrice"]), _dec(data["askPrice"])))
        if data.get("symbol") != market_id:
            raise ExchangeUnavailable(f"price answer for {data.get('symbol')!r}, not {market_id}")
        if bid <= 0 or ask < bid:
            raise ExchangeUnavailable(f"no usable order book for {symbol}")
        return Quote(symbol=symbol, bid=bid, ask=ask, ts=self.clock.now())

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]:
        if not 1 <= limit <= MAX_CANDLES:
            raise ValueError(f"limit must be between 1 and {MAX_CANDLES}")
        params = {"symbol": _market_id(symbol), "interval": timeframe.value, "limit": str(limit)}
        if start is not None:
            params["startTime"] = str(int(start.timestamp() * 1000))
        rows = self._read(lambda: self._client.publicGetKlines(params))
        candles = _parsed(lambda: [_candle(row) for row in rows])
        # Binance includes the bar in progress: only bars closed by now are returned.
        closed_by = self.clock.now() - timedelta(seconds=timeframe.seconds)
        return [c for c in candles if c.open_time <= closed_by]

    # ------------------------------------------------------------------ account

    def fetch_balances(self) -> dict[str, Balance]:
        client = self._private()
        data = self._read(lambda: client.privateGetAccount({"omitZeroBalances": "true"}))

        def parse() -> dict[str, Balance]:
            balances = {}
            for item in data["balances"]:
                free, locked = _dec(item["free"]), _dec(item["locked"])
                if free or locked:
                    balances[str(item["asset"])] = Balance(str(item["asset"]), free, locked)
            return balances

        return _parsed(parse)

    def fetch_key_permissions(self) -> dict[str, Any]:
        """What the API key may do, as Binance states it (``/sapi/v1/account/apiRestrictions``).

        Only on the real exchange: the testnet has no such endpoint.
        """
        if self.testnet:
            raise RuntimeError("the testnet does not report the permissions of its keys")
        client = self._private()
        data = self._read(lambda: client.sapiGetAccountApiRestrictions())
        return _parsed(lambda: dict(data))

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        params = _order_params(request)
        client = self._private()
        data = self._send(lambda: client.privatePostOrder(params))
        return _accepted(
            lambda: self._snapshot(data, request.symbol, trades=self._fills(data, request.symbol))
        )

    def place_oco(self, request: OcoRequest) -> tuple[OrderSnapshot, OrderSnapshot]:
        if request.side is not OrderSide.SELL:
            raise OrderRejected("only sell OCO lists are used", reason=RejectReason.OTHER)
        params = {
            "symbol": _market_id(request.symbol),
            "listClientOrderId": request.list_client_order_id,
            "side": "SELL",
            "quantity": canonical_str(request.quantity),
            "aboveType": "LIMIT_MAKER",
            "aboveClientOrderId": request.take_profit_client_order_id,
            "abovePrice": canonical_str(request.take_profit_price),
            "belowClientOrderId": request.stop_client_order_id,
            "belowStopPrice": canonical_str(request.stop_price),
            "newOrderRespType": "FULL",
        }
        if request.stop_limit_price is None:
            params["belowType"] = "STOP_LOSS"
        else:
            params["belowType"] = "STOP_LOSS_LIMIT"
            params["belowPrice"] = canonical_str(request.stop_limit_price)
            params["belowTimeInForce"] = "GTC"
        client = self._private()
        data = self._send(lambda: client.privatePostOrderListOco(params))

        def parse() -> tuple[OrderSnapshot, OrderSnapshot]:
            legs = {
                leg.client_order_id: leg
                for leg in (
                    self._snapshot(
                        report, request.symbol, list_client_order_id=request.list_client_order_id
                    )
                    for report in data["orderReports"]
                )
            }
            return legs[request.take_profit_client_order_id], legs[request.stop_client_order_id]

        return _accepted(parse)

    def fetch_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        client = self._private()
        params = {"symbol": _market_id(symbol), "origClientOrderId": client_order_id}
        try:
            data = self._read(
                lambda: client.privateGetOrder(params),
                missing=frozenset({NO_SUCH_ORDER, ORDER_ARCHIVED}),
            )
        except _Missing as exc:
            raise OrderNotFound(str(exc)) from None
        return _parsed(lambda: self._snapshot(data, symbol))

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        client = self._private()
        params = {"symbol": _market_id(symbol), "origClientOrderId": client_order_id}
        data = self._cancel(lambda: client.privateDeleteOrder(params))

        def parse() -> OrderSnapshot:
            # An OCO leg takes its whole list with it: the answer then lists both legs.
            for report in data.get("orderReports") or [data]:
                snapshot = self._snapshot(report, symbol)
                if snapshot.client_order_id == client_order_id:
                    return snapshot
            raise KeyError(client_order_id)

        return _parsed(parse)

    def cancel_order_list(self, symbol: str, list_client_order_id: str) -> list[OrderSnapshot]:
        client = self._private()
        params = {"symbol": _market_id(symbol), "listClientOrderId": list_client_order_id}
        data = self._cancel(lambda: client.privateDeleteOrderList(params))
        return _parsed(
            lambda: [
                self._snapshot(report, symbol, list_client_order_id=list_client_order_id)
                for report in data["orderReports"]
            ]
        )

    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]:
        client = self._private()
        params = {} if symbol is None else {"symbol": _market_id(symbol)}
        rows = _parsed(lambda: list(self._read(lambda: client.privateGetOpenOrders(params))))
        snapshots = []
        for row in rows:
            try:
                snapshots.append(self._snapshot(row, symbol or self._unified(row["symbol"])))
            except PARSE_ERRORS as exc:
                client_id = str(row.get("clientOrderId", "")) if isinstance(row, dict) else ""
                if parse_client_order_id(client_id) is not None:  # one of ours: never skipped
                    raise ExchangeUnavailable(f"unreadable open order {client_id}") from None
                log.warning("binance_foreign_order_skipped", error=type(exc).__name__)
        return snapshots

    def fetch_order_trades(self, symbol: str, exchange_order_id: str) -> list[ExecutedTrade]:
        client = self._private()
        params = {"symbol": _market_id(symbol), "orderId": exchange_order_id}
        data = self._read(lambda: client.privateGetMyTrades(params))
        return _parsed(lambda: [_trade(row, symbol) for row in data])

    # ------------------------------------------------------------------ requests

    def _private(self) -> Any:
        if not self._has_keys:
            raise RuntimeError("Binance account endpoints need an API key and secret")
        if not self._synced:
            self._sync_time()
        return self._client

    def _request(self, call: Callable[[], T]) -> T:
        try:
            return call()
        except _Reply:
            raise
        except ccxt.BaseError as exc:
            # CCXT's message holds the URL, and with it the signature: only the class is kept.
            raise _NoAnswer(f"no answer from Binance ({type(exc).__name__})") from None

    def _read(self, call: Callable[[], T], *, missing: frozenset[int] = frozenset()) -> T:
        """A GET, tried up to ``READ_ATTEMPTS`` times when the failure may be temporary."""
        failure = "no answer from Binance"
        for attempt in range(1, READ_ATTEMPTS + 1):
            try:
                return self._request(call)
            except _Reply as reply:
                if reply.code in missing:
                    raise _Missing(reply.text) from None
                throttled = _throttled(reply)
                if throttled is not None:
                    raise throttled from None
                if reply.code == INVALID_TIMESTAMP:
                    self._sync_time()
                elif reply.status < 500 and reply.code not in OUTCOME_UNKNOWN_CODES:
                    raise ExchangeUnavailable(reply.text) from None  # asking again changes nothing
                failure = reply.text
            except _NoAnswer as exc:
                failure = str(exc)
            if attempt < READ_ATTEMPTS:
                jitter = random.uniform(0.5, 1.0)  # noqa: S311 - spacing retries, not security
                self._sleep(BACKOFF_SECONDS * 2 ** (attempt - 1) * jitter)
        raise ExchangeUnavailable(failure)

    def _send(self, call: Callable[[], T]) -> T:
        """A new order: sent once. Without a certain answer its outcome is unknown."""
        try:
            return self._request(call)
        except _Reply as reply:
            raise self._order_error(reply) from None
        except _NoAnswer as exc:
            raise OrderOutcomeUnknown(str(exc)) from None

    def _order_error(self, reply: _Reply) -> ExchangeError:
        if reply.status == 418:
            return IpBanned(reply.text, retry_after=reply.retry_after)
        if reply.code == INVALID_TIMESTAMP:
            self._sync_time()
            return OrderRejected(reply.text, reason=RejectReason.CLOCK, code=reply.code)
        if (
            reply.status >= 500
            or reply.code in OUTCOME_UNKNOWN_CODES
            or (reply.code is None and reply.status not in DEFINITE_STATUSES)
        ):
            return OrderOutcomeUnknown(reply.text)
        return OrderRejected(
            reply.text, reason=_reject_reason(reply), code=reply.code, retry_after=reply.retry_after
        )

    def _cancel(self, call: Callable[[], T]) -> T:
        try:
            return self._request(call)
        except _Reply as reply:
            if reply.code in (CANCEL_REJECTED, NO_SUCH_ORDER) and (
                "restriction" not in reply.message.lower()
            ):
                raise OrderNotFound(reply.text) from None
            throttled = _throttled(reply)
            if throttled is not None:
                raise throttled from None
            if reply.code == INVALID_TIMESTAMP:
                self._sync_time()
            raise ExchangeUnavailable(reply.text) from None
        except _NoAnswer as exc:
            raise ExchangeUnavailable(str(exc)) from None

    def _exchange_info(self, params: dict[str, str]) -> list[Mapping[str, Any]]:
        data = self._read(
            lambda: self._client.publicGetExchangeInfo(params),
            missing=frozenset({INVALID_SYMBOL}),
        )
        return _parsed(lambda: list(data["symbols"]))

    def _sync_time(self) -> None:
        """Measure the offset between this clock and Binance's: signatures use Binance's time."""
        self._synced = True  # one attempt: after a failure, the next -1021 tries again
        try:
            before = self._client.milliseconds()
            data = self._request(lambda: self._client.publicGetTime())
            after = self._client.milliseconds()
            server = int(data["serverTime"])
        except (_Reply, _NoAnswer, *PARSE_ERRORS):
            log.warning("binance_time_sync_failed")
            return
        offset = (before + after) // 2 - server
        self._client.options["timeDifference"] = offset
        if abs(offset) >= CLOCK_WARNING_MS:
            log.warning("binance_clock_offset", offset_ms=offset)

    # ------------------------------------------------------------------ parsing

    def _snapshot(
        self,
        data: Mapping[str, Any],
        symbol: str,
        *,
        trades: tuple[ExecutedTrade, ...] = (),
        list_client_order_id: str | None = None,
    ) -> OrderSnapshot:
        # Cancellation answers carry our id as "origClientOrderId" ("clientOrderId" is the
        # id of the cancel request itself).
        client_id = str(data.get("origClientOrderId") or data["clientOrderId"])
        list_number = data.get("orderListId", -1)
        exchange_list_id = None if list_number in (None, -1, "-1") else str(list_number)
        if exchange_list_id is not None and list_client_order_id is None:
            list_client_order_id = _list_id_of(client_id)
        return OrderSnapshot(
            client_order_id=client_id,
            exchange_order_id=str(data["orderId"]),
            symbol=symbol,
            side=OrderSide(str(data["side"]).lower()),
            order_type=OrderType(str(data["type"]).lower()),
            status=_STATUSES[str(data["status"])],
            quantity=_dec(data["origQty"]),
            filled_quantity=_dec(data["executedQty"]),
            cumulative_quote=_dec(data["cummulativeQuoteQty"]),
            price=_positive(data.get("price")),
            stop_price=_positive(data.get("stopPrice")),
            list_client_order_id=list_client_order_id,
            exchange_list_id=exchange_list_id,
            ts=_first_time(data, ("updateTime", "transactTime", "time")) or self.clock.now(),
            trades=trades,
        )

    def _fills(self, data: Mapping[str, Any], symbol: str) -> tuple[ExecutedTrade, ...]:
        """Executions listed in a new order's answer: taker fills, all at the same time."""
        ts = _first_time(data, ("transactTime",)) or self.clock.now()
        side = OrderSide(str(data["side"]).lower())
        return tuple(
            ExecutedTrade(
                trade_id=str(fill["tradeId"]),
                exchange_order_id=str(data["orderId"]),
                symbol=symbol,
                side=side,
                price=_dec(fill["price"]),
                quantity=_dec(fill["qty"]),
                quote_quantity=_dec(fill["price"]) * _dec(fill["qty"]),
                fee=_dec(fill["commission"]),
                fee_asset=str(fill["commissionAsset"]),
                is_maker=False,
                ts=ts,
            )
            for fill in data.get("fills") or ()
        )

    def _unified(self, market_id: str) -> str:
        known = self._symbols.get(market_id)
        if known is not None:
            return known
        quote = self.quote_asset
        if market_id.endswith(quote) and len(market_id) > len(quote):
            return f"{market_id[: -len(quote)]}/{quote}"
        return market_id  # another market (someone else's order): left as Binance names it


# ---------------------------------------------------------------------- helpers


def _market_id(symbol: str) -> str:
    return symbol.replace("/", "")


def _order_params(request: OrderRequest) -> dict[str, str]:
    """Binance's parameters for one order; only those its type accepts are sent."""
    params = {
        "symbol": _market_id(request.symbol),
        "side": request.side.value.upper(),
        "type": request.order_type.value.upper(),
        "quantity": canonical_str(request.quantity),
        "newClientOrderId": request.client_order_id,
        "newOrderRespType": "FULL",
    }
    missing = None
    if request.order_type in _PRICED:
        if request.price is None:
            missing = "price"
        else:
            params["price"] = canonical_str(request.price)
    if request.order_type in _TRIGGERED:
        if request.stop_price is None:
            missing = "stop price"
        else:
            params["stopPrice"] = canonical_str(request.stop_price)
    if request.order_type in _TIMED:
        # Never a default: a LIMIT without time in force would rest on the book (GTC).
        if request.time_in_force is None:
            missing = "time in force"
        else:
            params["timeInForce"] = request.time_in_force.value.upper()
    if missing is not None:
        raise OrderRejected(
            f"not sent: {request.order_type.value} order without {missing}",
            reason=RejectReason.OTHER,
        )
    return params


def _reject_reason(reply: _Reply) -> RejectReason:
    text = reply.message.lower()
    if reply.status in (403, 429) or reply.code in RATE_LIMIT_CODES:
        return RejectReason.RATE_LIMIT
    if (
        reply.status in (401, 451)
        or reply.code in AUTH_CODES
        or any(refusal in text for refusal in ACCOUNT_REFUSALS)
    ):
        return RejectReason.AUTH
    if "insufficient balance" in text:
        return RejectReason.INSUFFICIENT_BALANCE
    if "would trigger immediately" in text:
        return RejectReason.WOULD_TRIGGER_IMMEDIATELY
    if "immediately match" in text:
        return RejectReason.WOULD_MATCH_IMMEDIATELY
    if "filter failure" in text or "price * qty" in text or reply.code == BAD_PRECISION:
        return RejectReason.FILTER
    return RejectReason.OTHER


def _throttled(reply: _Reply) -> ExchangeUnavailable | None:
    if reply.status == 418:
        return IpBanned(reply.text, retry_after=reply.retry_after)
    if reply.status in (403, 429) or reply.code in RATE_LIMIT_CODES:
        return RateLimited(reply.text, retry_after=reply.retry_after)
    return None


def _rules(entry: Mapping[str, Any]) -> SymbolRules:
    filters = {f["filterType"]: f for f in entry["filters"]}
    price, lot = filters["PRICE_FILTER"], filters["LOT_SIZE"]
    market = filters.get("MARKET_LOT_SIZE", {})
    notional = filters.get("NOTIONAL") or filters.get("MIN_NOTIONAL") or {}
    tick, step = _dec(price["tickSize"]), _dec(lot["stepSize"])
    if tick <= 0 or step <= 0:
        raise ValueError("no price or quantity grid")
    min_qty, max_qty = _dec(lot["minQty"]), _dec(lot["maxQty"])
    # MARKET_LOT_SIZE often has zeros, meaning "same as LOT_SIZE".
    market_step = _dec(market.get("stepSize", "0"))
    market_min = _dec(market.get("minQty", "0"))
    market_max = _dec(market.get("maxQty", "0"))
    base, quote = str(entry["baseAsset"]), str(entry["quoteAsset"])
    return SymbolRules(
        symbol=f"{base}/{quote}",
        base=base,
        quote=quote,
        trading=entry["status"] == "TRADING" and bool(entry.get("isSpotTradingAllowed", True)),
        tick_size=tick,
        step_size=step,
        min_qty=min_qty,
        max_qty=max_qty,
        market_step_size=market_step if market_step > 0 else step,
        market_min_qty=market_min if market_min > 0 else min_qty,
        market_max_qty=market_max if market_max > 0 else max_qty,
        min_notional=_dec(notional.get("minNotional", "0")),
        apply_min_notional_to_market=bool(
            notional.get("applyMinToMarket", notional.get("applyToMarket", True))
        ),
        order_types=frozenset(str(t) for t in entry["orderTypes"]),
        oco_allowed=bool(entry.get("ocoAllowed", False)),
    )


def _candle(row: Sequence[Any]) -> Candle:
    """A kline: [open time, open, high, low, close, volume, close time, ...]."""
    return Candle(
        open_time=_ms(row[0]),
        open=_dec(row[1]),
        high=_dec(row[2]),
        low=_dec(row[3]),
        close=_dec(row[4]),
        volume=_dec(row[5]),
    )


def _trade(row: Mapping[str, Any], symbol: str) -> ExecutedTrade:
    price, quantity = _dec(row["price"]), _dec(row["qty"])
    return ExecutedTrade(
        trade_id=str(row["id"]),
        exchange_order_id=str(row["orderId"]),
        symbol=symbol,
        side=OrderSide.BUY if row["isBuyer"] else OrderSide.SELL,
        price=price,
        quantity=quantity,
        quote_quantity=price * quantity,  # as for the fills of a new order
        fee=_dec(row["commission"]),
        fee_asset=str(row["commissionAsset"]),
        is_maker=bool(row["isMaker"]),
        ts=_ms(row["time"]),
    )


def _list_id_of(client_order_id: str) -> str | None:
    """Our OCO legs share the ULID of their list: the list id follows from a leg's id."""
    parsed = parse_client_order_id(client_order_id)
    if parsed is None or parsed.role not in (IdRole.STOP_LOSS, IdRole.TAKE_PROFIT):
        return None
    return order_list_id(parsed.mode, parsed.ulid)


def _parsed(parse: Callable[[], T]) -> T:
    """Read an answer; one that does not have the expected shape is a failed read."""
    try:
        return parse()
    except PARSE_ERRORS as exc:
        raise ExchangeUnavailable(
            f"unreadable answer from Binance ({type(exc).__name__})"
        ) from None


def _accepted(parse: Callable[[], T]) -> T:
    """Read the answer to a new order: if it cannot be read, the order may still exist."""
    try:
        return parse()
    except PARSE_ERRORS as exc:
        raise OrderOutcomeUnknown(
            f"order accepted, answer unreadable ({type(exc).__name__})"
        ) from None


def _dec(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise TypeError(f"expected a decimal string, got {type(value).__name__}")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("not a number") from None
    if not number.is_finite():
        raise ValueError("not a finite number")
    return canonical(number)


def _positive(value: Any) -> Decimal | None:
    if value is None:
        return None
    number = _dec(value)
    return number if number > 0 else None


def _ms(value: Any) -> datetime:
    return datetime.fromtimestamp(int(value) / 1000, tz=UTC)


def _first_time(data: Mapping[str, Any], keys: Iterable[str]) -> datetime | None:
    for key in keys:
        value = data.get(key)
        if value is not None and int(value) > 0:
            return _ms(value)
    return None


def _int_or_none(value: Any) -> int | None:
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None
