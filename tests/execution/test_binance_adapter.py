"""Binance adapter: what is sent, how answers are read, how each failure is classified.

Requests go through CCXT's real client down to a fake HTTP layer: signing and
HTTP handling are CCXT's own, the answers are Binance's documented formats.
"""

# ruff: noqa: E501 - Binance's error messages are quoted verbatim in the tables below

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import requests

from ksb.core.enums import (
    Mode,
    OrderRole,
    OrderSide,
    OrderStatus,
    OrderType,
    Timeframe,
    TimeInForce,
)
from ksb.core.ids import client_order_id, new_ulid, order_list_id
from ksb.execution.adapters.base import (
    ExchangeError,
    ExchangeUnavailable,
    IpBanned,
    OcoRequest,
    OrderNotFound,
    OrderOutcomeUnknown,
    OrderRejected,
    OrderRequest,
    RateLimited,
    RejectReason,
)
from ksb.execution.adapters.binance import BinanceAdapter
from tests.support.clock import FakeClock
from tests.support.fake_binance import (
    SERVER_MS,
    FakeBinance,
    book_ticker,
    error,
    order,
    symbol_info,
)

D = Decimal
ORDER = "/api/v3/order"
OCO = "/api/v3/orderList/oco"
ORDER_LIST = "/api/v3/orderList"
ENTRY_ID = client_order_id(Mode.TESTNET, OrderRole.ENTRY)
STOP_ID = client_order_id(Mode.TESTNET, OrderRole.STOP_LOSS)


@pytest.fixture
def binance() -> FakeBinance:
    return FakeBinance()


def _adapter(binance: FakeBinance, *, keys: bool = True) -> tuple[BinanceAdapter, list[float]]:
    sleeps: list[float] = []
    adapter = BinanceAdapter(
        api_key="test-key" if keys else None,
        api_secret="test-secret" if keys else None,
        testnet=True,
        quote_asset="USDC",
        clock=FakeClock(),
        sleep=sleeps.append,
    )
    adapter._client.enableRateLimit = False  # no pauses between requests in tests
    adapter._client.session.mount("https://", binance)
    return adapter, sleeps


@pytest.fixture
def adapter(binance: FakeBinance) -> BinanceAdapter:
    return _adapter(binance)[0]


def _entry(**overrides: Any) -> OrderRequest:
    values: dict[str, Any] = {
        "client_order_id": ENTRY_ID,
        "symbol": "BTC/USDC",
        "side": OrderSide.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": D("0.00100"),
        "price": D("90450.50"),
        "time_in_force": TimeInForce.IOC,
    }
    values.update(overrides)
    return OrderRequest(**values)


def _filled_entry() -> dict[str, Any]:
    return order(
        clientOrderId=ENTRY_ID,
        type="LIMIT",
        side="BUY",
        timeInForce="IOC",
        price="90450.50000000",
        stopPrice=None,
        status="FILLED",
        executedQty="0.00100000",
        cummulativeQuoteQty="90.40050000",
        transactTime=SERVER_MS,
        fills=[
            {
                "price": "90400.00000000",
                "qty": "0.00060000",
                "commission": "0.00000060",
                "commissionAsset": "BTC",
                "tradeId": 501,
            },
            {
                "price": "90401.25000000",
                "qty": "0.00040000",
                "commission": "0.00000040",
                "commissionAsset": "BTC",
                "tradeId": 502,
            },
        ],
    )


# ---------------------------------------------------------------------- new orders


def test_an_entry_is_sent_signed_with_exactly_binance_parameters(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("POST", ORDER, _filled_entry())

    snapshot = adapter.place_order(_entry())

    call = binance.last("POST", ORDER)
    assert {k: v for k, v in call.params.items() if k not in ("timestamp", "signature")} == {
        "symbol": "BTCUSDC",
        "side": "BUY",
        "type": "LIMIT",
        "timeInForce": "IOC",
        "quantity": "0.001",
        "price": "90450.5",
        "newClientOrderId": ENTRY_ID,
        "newOrderRespType": "FULL",
        "recvWindow": "5000",
    }
    assert call.params["signature"] and call.headers["X-MBX-APIKEY"] == "test-key"
    assert binance.count("GET", "/api/v3/time") == 1  # clock offset measured before signing
    assert (snapshot.client_order_id, snapshot.symbol, snapshot.status) == (
        ENTRY_ID,
        "BTC/USDC",
        OrderStatus.FILLED,
    )
    assert (snapshot.filled_quantity, snapshot.cumulative_quote) == (D("0.001"), D("90.4005"))
    first, second = snapshot.trades
    assert (first.trade_id, first.price, first.quantity, first.fee, first.fee_asset) == (
        "501",
        D("90400"),
        D("0.0006"),
        D("0.0000006"),
        "BTC",
    )
    assert (second.quote_quantity, second.is_maker) == (D("36.1605"), False)
    assert first.ts == datetime.fromtimestamp(SERVER_MS / 1000, tz=UTC)


def test_only_the_parameters_an_order_type_accepts_are_sent(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("POST", ORDER, order(clientOrderId=STOP_ID))

    adapter.place_order(
        _entry(
            client_order_id=STOP_ID,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_LOSS,
            price=D("88000"),  # ignored: a stop-market has no price
            stop_price=D("88200.00"),
            time_in_force=TimeInForce.GTC,  # ignored as well
        )
    )

    params = binance.last("POST", ORDER).params
    assert params["type"] == "STOP_LOSS" and params["stopPrice"] == "88200"
    assert "price" not in params and "timeInForce" not in params


@pytest.mark.parametrize(
    ("overrides", "missing"),
    [
        ({"time_in_force": None}, "time in force"),  # would rest on the book as GTC
        ({"price": None}, "price"),
        ({"order_type": OrderType.STOP_LOSS, "side": OrderSide.SELL}, "stop price"),
    ],
)
def test_an_incomplete_order_is_refused_without_sending_anything(
    binance: FakeBinance, adapter: BinanceAdapter, overrides: dict[str, Any], missing: str
) -> None:
    with pytest.raises(OrderRejected, match=missing) as refused:
        adapter.place_order(_entry(**overrides))

    assert refused.value.reason is RejectReason.OTHER
    assert binance.count("POST", ORDER) == 0


def test_a_protective_oco_uses_the_order_list_endpoint(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    ulid = new_ulid()
    list_id = order_list_id(Mode.TESTNET, ulid)
    target_id = client_order_id(Mode.TESTNET, OrderRole.TAKE_PROFIT, ulid)
    stop_id = client_order_id(Mode.TESTNET, OrderRole.STOP_LOSS, ulid)
    binance.answer(
        "POST",
        OCO,
        {
            "orderListId": 7,
            "listClientOrderId": list_id,
            "orders": [],
            "orderReports": [
                order(clientOrderId=stop_id, orderId=40, orderListId=7, transactTime=SERVER_MS),
                order(
                    clientOrderId=target_id,
                    orderId=41,
                    orderListId=7,
                    type="LIMIT_MAKER",
                    price="95000.00000000",
                    stopPrice=None,
                    transactTime=SERVER_MS,
                ),
            ],
        },
    )

    target, stop = adapter.place_oco(
        OcoRequest(
            list_client_order_id=list_id,
            symbol="BTC/USDC",
            quantity=D("0.00099"),
            take_profit_client_order_id=target_id,
            take_profit_price=D("95000"),
            stop_client_order_id=stop_id,
            stop_price=D("88200"),
            stop_limit_price=None,
        )
    )

    params = binance.last("POST", OCO).params
    assert {k: params[k] for k in ("aboveType", "abovePrice", "belowType", "belowStopPrice")} == {
        "aboveType": "LIMIT_MAKER",
        "abovePrice": "95000",
        "belowType": "STOP_LOSS",
        "belowStopPrice": "88200",
    }
    assert "belowPrice" not in params and params["side"] == "SELL"
    assert (target.client_order_id, target.order_type, target.price) == (
        target_id,
        OrderType.LIMIT_MAKER,
        D("95000"),
    )
    assert (stop.client_order_id, stop.stop_price, stop.exchange_list_id) == (
        stop_id,
        D("88200"),
        "7",
    )
    assert stop.list_client_order_id == list_id


def test_an_oco_with_a_stop_limit_sends_its_limit_price(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("POST", OCO, error(-1013, "Filter failure: PRICE_FILTER"), status=400)

    with pytest.raises(OrderRejected):
        adapter.place_oco(
            OcoRequest(
                list_client_order_id="l",
                symbol="BTC/USDC",
                quantity=D("1"),
                take_profit_client_order_id="t",
                take_profit_price=D("95000"),
                stop_client_order_id="s",
                stop_price=D("88200"),
                stop_limit_price=D("87318"),
            )
        )

    params = binance.last("POST", OCO).params
    assert (params["belowType"], params["belowPrice"], params["belowTimeInForce"]) == (
        "STOP_LOSS_LIMIT",
        "87318",
        "GTC",
    )


# ---------------------------------------------------------------------- order failures


@pytest.mark.parametrize(
    ("status", "body", "headers", "reason"),
    [
        (400, error(-2010, "Account has insufficient balance for requested action."), {}, "insufficient_balance"),
        (400, error(-2010, "Order would trigger immediately."), {}, "would_trigger_immediately"),
        (400, error(-2010, "Order would immediately match and take."), {}, "would_match_immediately"),
        (400, error(-1013, "Filter failure: NOTIONAL"), {}, "filter"),
        (400, error(-1111, "Precision is over the maximum defined for this asset."), {}, "filter"),
        (429, error(-1003, "Too many requests."), {"Retry-After": "7"}, "rate_limit"),
        (429, error(-1015, "Too many new orders."), {}, "rate_limit"),
        (401, error(-2015, "Invalid API-key, IP, or permissions for action."), {}, "auth"),
        (400, error(-1022, "Signature for this request is not valid."), {}, "auth"),
        (451, error(0, "Service unavailable from a restricted location"), {}, "auth"),
        (400, error(-2010, "This symbol is not permitted for this account."), {}, "auth"),
        (400, error(-2010, "Market is closed."), {}, "other"),
    ],
)  # fmt: skip
def test_refusals_are_certain_and_classified(
    binance: FakeBinance,
    adapter: BinanceAdapter,
    status: int,
    body: dict[str, Any],
    headers: dict[str, str],
    reason: str,
) -> None:
    binance.answer("POST", ORDER, body, status=status, headers=headers)

    with pytest.raises(OrderRejected) as refused:
        adapter.place_order(_entry())

    assert refused.value.reason is RejectReason(reason)
    assert refused.value.code == body["code"]
    if headers:
        assert refused.value.retry_after == 7.0
    assert binance.count("POST", ORDER) == 1


@pytest.mark.parametrize(
    "failure",
    [
        (500, error(-1000, "An unknown error occurred while processing the request.")),
        (502, error(-9999, "Bad gateway.")),  # any 5xx, whatever the code
        (503, b"<html>Service Unavailable</html>"),
        (400, error(-1007, "Timeout waiting for response from backend server. Send status unknown; execution status unknown.")),
        (400, error(-1006, "An unexpected response was received from the message bus. Execution status unknown.")),
        (400, b"<html>Bad Request</html>"),
        (200, b"not json at all"),
        (200, {"symbol": "BTCUSDC"}),
        requests.exceptions.ReadTimeout("read timed out"),
        requests.exceptions.ConnectionError("connection reset by peer"),
    ],
)  # fmt: skip
def test_an_order_without_a_certain_answer_is_unknown_and_never_sent_again(
    binance: FakeBinance, adapter: BinanceAdapter, failure: Any
) -> None:
    if isinstance(failure, BaseException):
        binance.fail("POST", ORDER, failure)
    else:
        status, body = failure
        binance.answer("POST", ORDER, body, status=status)

    with pytest.raises(OrderOutcomeUnknown):
        adapter.place_order(_entry())

    assert binance.count("POST", ORDER) == 1


def test_a_ban_stops_everything(binance: FakeBinance, adapter: BinanceAdapter) -> None:
    binance.answer("POST", ORDER, error(-1003, "Way too many requests; IP banned."), status=418,
                   headers={"Retry-After": "120"})  # fmt: skip

    with pytest.raises(IpBanned) as banned:
        adapter.place_order(_entry())

    assert banned.value.retry_after == 120.0


def test_a_clock_out_of_window_resyncs_and_the_order_is_not_resent(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("GET", "/api/v3/account", {"balances": []})
    adapter.fetch_balances()  # first private request: offset measured once
    binance.answer("POST", ORDER, error(-1021, "Timestamp for this request is outside of the recvWindow."), status=400)  # fmt: skip

    with pytest.raises(OrderRejected) as refused:
        adapter.place_order(_entry())

    assert refused.value.reason is RejectReason.CLOCK
    assert binance.count("POST", ORDER) == 1
    assert binance.count("GET", "/api/v3/time") == 2


def test_messages_never_carry_urls_signatures_or_keys(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.fail("POST", ORDER, requests.exceptions.ConnectionError("https://x/?signature=abc"))
    binance.answer("GET", ORDER, error(-1102, "Mandatory parameter was not sent."), status=400)

    errors: list[ExchangeError] = []
    for action in (
        lambda: adapter.place_order(_entry()),
        lambda: adapter.fetch_order("BTC/USDC", ENTRY_ID),
    ):
        with pytest.raises(ExchangeError) as caught:
            action()
        errors.append(caught.value)

    for exc in errors:
        text = str(exc)
        assert "://" not in text and "signature" not in text and "test-key" not in text
        assert exc.__suppress_context__  # the CCXT exception, URL included, is not chained


# ---------------------------------------------------------------------- reads


def test_a_read_is_tried_again_after_a_temporary_failure(binance: FakeBinance) -> None:
    adapter, sleeps = _adapter(binance)
    binance.answer("GET", ORDER, b"bad gateway", status=502)
    binance.fail("GET", ORDER, requests.exceptions.ReadTimeout("read timed out"))
    binance.answer("GET", ORDER, order(clientOrderId=STOP_ID, status="FILLED", executedQty="0.00100000", cummulativeQuoteQty="88.10000000"))  # fmt: skip

    snapshot = adapter.fetch_order("BTC/USDC", STOP_ID)

    assert (snapshot.status, snapshot.cumulative_quote) == (OrderStatus.FILLED, D("88.1"))
    assert binance.count("GET", ORDER) == 3
    assert len(sleeps) == 2 and sleeps[0] <= 0.5 < sleeps[1] * 2 <= 2.0
    assert binance.last("GET", ORDER).params["origClientOrderId"] == STOP_ID


def test_a_read_gives_up_after_three_attempts(binance: FakeBinance) -> None:
    adapter, sleeps = _adapter(binance)
    binance.fail("GET", "/api/v3/ticker/bookTicker", requests.exceptions.ConnectTimeout("timeout"))

    with pytest.raises(ExchangeUnavailable):
        adapter.fetch_quote("BTC/USDC")

    assert binance.count("GET", "/api/v3/ticker/bookTicker") == 3 and len(sleeps) == 2


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, error(-2013, "Order does not exist."), OrderNotFound),
        (400, error(-2026, "Order was canceled or expired with no executed qty over 90 days ago and has been archived."), OrderNotFound),
        (429, error(-1003, "Too many requests."), RateLimited),
        (418, error(-1003, "IP banned."), IpBanned),
        (400, error(-1102, "Mandatory parameter was not sent."), ExchangeUnavailable),
        (401, error(-2015, "Invalid API-key, IP, or permissions for action."), ExchangeUnavailable),
    ],
)  # fmt: skip
def test_a_definite_answer_to_a_read_is_not_asked_again(
    binance: FakeBinance,
    adapter: BinanceAdapter,
    status: int,
    body: dict[str, Any],
    expected: type[Exception],
) -> None:
    binance.answer("GET", ORDER, body, status=status)

    with pytest.raises(expected):
        adapter.fetch_order("BTC/USDC", STOP_ID)

    assert binance.count("GET", ORDER) == 1


def test_a_read_out_of_the_time_window_is_repeated_after_resyncing(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("GET", "/api/v3/account", error(-1021, "Timestamp for this request was 1000ms ahead of the server's time."), status=400)  # fmt: skip
    binance.answer("GET", "/api/v3/account", {"balances": [
        {"asset": "USDC", "free": "1000.50000000", "locked": "0.00000000"},
        {"asset": "BTC", "free": "0.00000000", "locked": "0.00100000"},
        {"asset": "ETH", "free": "0.00000000", "locked": "0.00000000"},
    ]})  # fmt: skip

    balances = adapter.fetch_balances()

    assert {a: (b.free, b.locked) for a, b in balances.items()} == {
        "USDC": (D("1000.5"), D("0")),
        "BTC": (D("0"), D("0.001")),
    }
    assert binance.count("GET", "/api/v3/time") == 2
    assert binance.last("GET", "/api/v3/account").params["omitZeroBalances"] == "true"


def test_open_orders_of_the_whole_account(binance: FakeBinance, adapter: BinanceAdapter) -> None:
    ulid = new_ulid()
    leg = client_order_id(Mode.TESTNET, OrderRole.STOP_LOSS, ulid)
    binance.answer("GET", "/api/v3/openOrders", [
        order(clientOrderId=leg, orderListId=7),
        order(symbol="ETHBTC", clientOrderId="web_manual", type="LIMIT", side="BUY", price="0.03"),
        order(symbol="SOLUSDC", clientOrderId="web_other", type="TRAILING_SOMETHING"),
    ])  # fmt: skip

    orders = adapter.fetch_open_orders()

    assert [(o.symbol, o.client_order_id) for o in orders] == [
        ("BTC/USDC", leg),
        ("ETHBTC", "web_manual"),  # someone else's market: named as Binance names it
    ]  # the unreadable foreign order is skipped
    assert orders[0].list_client_order_id == order_list_id(Mode.TESTNET, ulid)
    assert "symbol" not in binance.last("GET", "/api/v3/openOrders").params


def test_an_unreadable_order_of_ours_fails_the_read(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("GET", "/api/v3/openOrders", [order(clientOrderId=STOP_ID, status="WEIRD")])

    with pytest.raises(ExchangeUnavailable):
        adapter.fetch_open_orders("BTC/USDC")


def test_the_executions_of_an_order(binance: FakeBinance, adapter: BinanceAdapter) -> None:
    binance.answer("GET", "/api/v3/myTrades", [{
        "symbol": "BTCUSDC", "id": 77, "orderId": 28, "orderListId": -1, "price": "88150.10000000",
        "qty": "0.00099000", "quoteQty": "87.26859900", "commission": "0.08726860",
        "commissionAsset": "USDC", "time": SERVER_MS, "isBuyer": False, "isMaker": True,
        "isBestMatch": True,
    }])  # fmt: skip

    [trade] = adapter.fetch_order_trades("BTC/USDC", "28")

    assert (trade.trade_id, trade.exchange_order_id, trade.side, trade.is_maker) == (
        "77",
        "28",
        OrderSide.SELL,
        True,
    )
    assert (trade.quote_quantity, trade.fee, trade.fee_asset) == (
        D("87.268599"),
        D("0.0872686"),
        "USDC",
    )
    assert binance.last("GET", "/api/v3/myTrades").params["orderId"] == "28"


# ---------------------------------------------------------------------- cancels


def test_a_cancel_answer_is_read_with_the_original_client_id(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("DELETE", ORDER, order(origClientOrderId=STOP_ID, clientOrderId="cancel-1", status="CANCELED"))  # fmt: skip

    snapshot = adapter.cancel_order("BTC/USDC", STOP_ID)

    assert (snapshot.client_order_id, snapshot.status) == (STOP_ID, OrderStatus.CANCELED)


def test_cancelling_an_oco_leg_reports_that_leg(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("DELETE", ORDER, {"orderListId": 7, "orderReports": [
        order(origClientOrderId="other-leg", clientOrderId="c1", status="CANCELED", orderListId=7),
        order(origClientOrderId=STOP_ID, clientOrderId="c2", status="CANCELED", orderListId=7),
    ]})  # fmt: skip

    assert adapter.cancel_order("BTC/USDC", STOP_ID).client_order_id == STOP_ID


def test_cancelling_a_list_reports_both_legs(binance: FakeBinance, adapter: BinanceAdapter) -> None:
    binance.answer("DELETE", ORDER_LIST, {"orderListId": 7, "orderReports": [
        order(origClientOrderId="a", clientOrderId="c1", status="CANCELED", orderListId=7),
        order(origClientOrderId="b", clientOrderId="c2", status="CANCELED", orderListId=7),
    ]})  # fmt: skip

    legs = adapter.cancel_order_list("BTC/USDC", "KSB-list")

    assert [leg.client_order_id for leg in legs] == ["a", "b"]
    assert {leg.list_client_order_id for leg in legs} == {"KSB-list"}
    assert binance.last("DELETE", ORDER_LIST).params["listClientOrderId"] == "KSB-list"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, error(-2011, "Unknown order sent."), OrderNotFound),
        (400, error(-2011, "Order was not canceled due to cancel restrictions."), ExchangeUnavailable),
        (503, b"unavailable", ExchangeUnavailable),
        (429, error(-1003, "Too many requests."), RateLimited),
    ],
)  # fmt: skip
def test_cancel_failures(
    binance: FakeBinance,
    adapter: BinanceAdapter,
    status: int,
    body: Any,
    expected: type[Exception],
) -> None:
    binance.answer("DELETE", ORDER, body, status=status)

    with pytest.raises(expected):
        adapter.cancel_order("BTC/USDC", STOP_ID)

    assert binance.count("DELETE", ORDER) == 1  # never repeated here: the caller checks first


# ---------------------------------------------------------------------- rules and keys


def test_rules_fill_market_lot_gaps_from_the_lot_size(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    binance.answer("GET", "/api/v3/exchangeInfo", {"symbols": [symbol_info("BTC")]})

    rules = adapter.load_rules(["BTC/USDC"])["BTC/USDC"]

    assert (rules.market_step_size, rules.market_min_qty, rules.market_max_qty) == (
        D("0.00001"),
        D("0.00001"),
        D("66.3"),
    )
    assert rules.stop_market_allowed and rules.min_notional == D("5")
    assert binance.last("GET", "/api/v3/exchangeInfo").params["symbols"] == '["BTCUSDC"]'


def test_an_unknown_symbol_does_not_hide_the_others(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    path = "/api/v3/exchangeInfo"
    binance.answer("GET", path, error(-1121, "Invalid symbol."), status=400)  # the batch
    binance.answer("GET", path, {"symbols": [symbol_info("BTC")]})
    binance.answer("GET", path, error(-1121, "Invalid symbol."), status=400)
    no_grid = symbol_info("ETH", PRICE_FILTER={"tickSize": "0.00000000"})
    binance.answer("GET", path, {"symbols": [no_grid]})

    rules = adapter.load_rules(["BTC/USDC", "NOPE/USDC", "ETH/USDC"])

    assert list(rules) == ["BTC/USDC"]  # the engine refuses to start with the others missing


def test_account_endpoints_need_keys(binance: FakeBinance) -> None:
    adapter, _ = _adapter(binance, keys=False)

    with pytest.raises(RuntimeError):
        adapter.fetch_balances()
    assert binance.calls == []


def _real_account(binance: FakeBinance) -> BinanceAdapter:
    adapter = BinanceAdapter(
        api_key="real-key",
        api_secret="real-secret",
        testnet=False,
        quote_asset="USDC",
        clock=FakeClock(),
        sleep=lambda _seconds: None,
    )
    adapter._client.enableRateLimit = False
    adapter._client.session.mount("https://", binance)
    return adapter


def test_the_key_permissions_come_signed_from_the_real_exchange(binance: FakeBinance) -> None:
    adapter = _real_account(binance)
    answer = {"ipRestrict": True, "enableWithdrawals": False, "createTime": 1623840271000}
    binance.answer("GET", "/sapi/v1/account/apiRestrictions", answer)

    assert adapter.fetch_key_permissions() == answer

    call = binance.last("GET", "/sapi/v1/account/apiRestrictions")
    assert call.headers["X-MBX-APIKEY"] == "real-key"
    assert "signature" in call.params and "timestamp" in call.params


def test_unreadable_or_missing_key_permissions_are_a_failed_read(binance: FakeBinance) -> None:
    adapter = _real_account(binance)
    binance.answer("GET", "/sapi/v1/account/apiRestrictions", ["not", "an", "object"])
    with pytest.raises(ExchangeUnavailable, match="unreadable"):
        adapter.fetch_key_permissions()

    binance.answers.clear()
    binance.answer("GET", "/sapi/v1/account/apiRestrictions", error(-2015, "Invalid API-key, IP, or permissions for action."), status=401)  # fmt: skip
    with pytest.raises(ExchangeUnavailable, match="-2015"):
        adapter.fetch_key_permissions()


def test_the_testnet_has_no_key_permissions(binance: FakeBinance, adapter: BinanceAdapter) -> None:
    with pytest.raises(RuntimeError, match="testnet"):
        adapter.fetch_key_permissions()
    assert binance.calls == []


def test_timeout_and_time_window_come_from_the_settings(binance: FakeBinance) -> None:
    adapter = BinanceAdapter(
        api_key="test-key",
        api_secret="test-secret",
        testnet=True,
        quote_asset="USDC",
        clock=FakeClock(),
        timeout_seconds=4,
        recv_window_ms=3000,
    )
    adapter._client.enableRateLimit = False
    adapter._client.session.mount("https://", binance)
    binance.answer("GET", "/api/v3/account", {"balances": []})

    adapter.fetch_balances()

    assert adapter._client.timeout == 4000
    assert binance.last("GET", "/api/v3/account").params["recvWindow"] == "3000"
    assert "testnet.binance.vision" in adapter._client.urls["api"]["private"]


def test_a_quote_is_the_best_bid_and_ask(binance: FakeBinance, adapter: BinanceAdapter) -> None:
    binance.answer("GET", "/api/v3/ticker/bookTicker", book_ticker("BTCUSDC", "89990.01", "90000"))

    quote = adapter.fetch_quote("BTC/USDC")

    assert (quote.symbol, quote.bid, quote.ask) == ("BTC/USDC", D("89990.01"), D("90000"))
    assert binance.last("GET", "/api/v3/ticker/bookTicker").params == {"symbol": "BTCUSDC"}


@pytest.mark.parametrize(
    "answer",
    [
        book_ticker("ETHUSDC", "2999", "3000"),  # another symbol: never priced as BTC
        book_ticker("BTCUSDC", "0.00000000", "0.00000000"),  # empty book
        book_ticker("BTCUSDC", "90010", "90000"),  # crossed
    ],
)
def test_an_unusable_quote_is_not_used(
    binance: FakeBinance, adapter: BinanceAdapter, answer: dict[str, Any]
) -> None:
    binance.answer("GET", "/api/v3/ticker/bookTicker", answer)

    with pytest.raises(ExchangeUnavailable):
        adapter.fetch_quote("BTC/USDC")


@pytest.mark.parametrize(
    "info",
    [
        symbol_info("BTC") | {"status": "BREAK"},
        symbol_info("BTC") | {"isSpotTradingAllowed": False},
    ],
)
def test_a_symbol_not_open_to_spot_trading_is_not_tradeable(
    binance: FakeBinance, adapter: BinanceAdapter, info: dict[str, Any]
) -> None:
    binance.answer("GET", "/api/v3/exchangeInfo", {"symbols": [info]})

    assert not adapter.load_rules(["BTC/USDC"])["BTC/USDC"].trading


def _kline(open_ms: int, close: str) -> list[Any]:
    return [open_ms, "100.0", "101.5", "99.5", close, "12.5", open_ms + 3_599_999, "1250", 42]


HOUR_MS = 3_600_000
OPEN_8 = int(datetime(2026, 12, 3, 8, tzinfo=UTC).timestamp() * 1000)  # the clock: 08:00:05


def test_candles_are_closed_bars_oldest_first(
    binance: FakeBinance, adapter: BinanceAdapter
) -> None:
    bars = [_kline(OPEN_8 - 2 * HOUR_MS, "100.5"), _kline(OPEN_8 - HOUR_MS, "101")]
    binance.answer("GET", "/api/v3/klines", [*bars, _kline(OPEN_8, "101.2")])  # last: still open

    candles = adapter.fetch_candles("BTC/USDC", Timeframe.H1, limit=3)

    assert [c.open_time for c in candles] == [
        datetime(2026, 12, 3, 6, tzinfo=UTC),
        datetime(2026, 12, 3, 7, tzinfo=UTC),
    ]
    first = candles[0]
    assert (first.open, first.high, first.low, first.close, first.volume) == (
        D("100.0"),
        D("101.5"),
        D("99.5"),
        D("100.5"),
        D("12.5"),
    )
    assert binance.last("GET", "/api/v3/klines").params == {
        "symbol": "BTCUSDC",
        "interval": "1h",
        "limit": "3",
    }


def test_candles_from_a_start_time(binance: FakeBinance, adapter: BinanceAdapter) -> None:
    binance.answer("GET", "/api/v3/klines", [])

    assert (
        adapter.fetch_candles("ETH/USDC", Timeframe.D1, start=datetime(2024, 1, 1, tzinfo=UTC))
        == []
    )
    params = binance.last("GET", "/api/v3/klines").params
    assert params["startTime"] == "1704067200000"
    assert params["limit"] == "1000"


@pytest.mark.parametrize("answer", [[["not", "a", "kline"]], {"code": 0}])
def test_unreadable_candles_are_a_failed_read(
    binance: FakeBinance, adapter: BinanceAdapter, answer: Any
) -> None:
    binance.answer("GET", "/api/v3/klines", answer)

    with pytest.raises(ExchangeUnavailable):
        adapter.fetch_candles("BTC/USDC", Timeframe.H4)
