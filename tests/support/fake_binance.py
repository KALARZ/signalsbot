"""Binance's REST API as far as the adapter tests need it: canned answers per endpoint.

Mounted on the requests session of CCXT's client, so every request goes
through CCXT's real code (signing, HTTP handling) before reaching it.
"""

from __future__ import annotations

import http
import json
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

SERVER_MS = 1_764_748_800_000  # a fixed server time


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    params: dict[str, str]
    headers: dict[str, str]


class FakeBinance(BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.answers: dict[tuple[str, str], deque[Any]] = defaultdict(deque)
        self.calls: list[Call] = []
        self.answer("GET", "/api/v3/time", {"serverTime": SERVER_MS})

    def answer(
        self,
        method: str,
        path: str,
        body: Any,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Queue an answer. The last one in a queue is repeated for later requests.

        ``body`` may be a function of the request parameters, to answer per symbol.
        """
        self.answers[(method, path)].append((status, body, headers or {}))

    def fail(self, method: str, path: str, error: BaseException) -> None:
        """Queue a failure without answer (timeout, connection error)."""
        self.answers[(method, path)].append(error)

    def count(self, method: str, path: str) -> int:
        return sum(1 for c in self.calls if (c.method, c.path) == (method, path))

    def last(self, method: str, path: str) -> Call:
        return [c for c in self.calls if (c.method, c.path) == (method, path)][-1]

    def send(self, request: Any, **_kwargs: Any) -> requests.Response:
        url = urlsplit(request.url)
        params = dict(parse_qsl(url.query))
        if request.body:
            body = request.body.decode() if isinstance(request.body, bytes) else request.body
            params.update(parse_qsl(body))
        self.calls.append(Call(request.method, url.path, params, dict(request.headers)))
        queue = self.answers[(request.method, url.path)]
        if not queue:
            raise AssertionError(f"unexpected request {request.method} {url.path}")
        item = queue.popleft() if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        status, body, headers = item
        if callable(body):
            body = body(params)
        response = requests.Response()
        response.status_code = status
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        response.headers = CaseInsensitiveDict({"Content-Type": "application/json", **headers})
        response.reason = http.HTTPStatus(status).phrase
        response.url = request.url
        response.request = request
        response.encoding = "utf-8"
        return response

    def close(self) -> None:
        pass


def order(**overrides: Any) -> dict[str, Any]:
    """An order as Binance returns it (GET /api/v3/order)."""
    data: dict[str, Any] = {
        "symbol": "BTCUSDC",
        "orderId": 28,
        "orderListId": -1,
        "clientOrderId": "x",
        "price": "0.00000000",
        "origQty": "0.00100000",
        "executedQty": "0.00000000",
        "cummulativeQuoteQty": "0.00000000",
        "status": "NEW",
        "timeInForce": "GTC",
        "type": "STOP_LOSS",
        "side": "SELL",
        "stopPrice": "88200.00000000",
        "icebergQty": "0.00000000",
        "time": SERVER_MS,
        "updateTime": SERVER_MS + 1000,
        "isWorking": False,
        "workingTime": -1,
        "origQuoteOrderQty": "0.00000000",
        "selfTradePreventionMode": "EXPIRE_MAKER",
    }
    data.update(overrides)
    return data


def error(code: int, msg: str) -> dict[str, Any]:
    return {"code": code, "msg": msg}


def symbol_info(base: str, quote: str = "USDC", **filters: dict[str, Any]) -> dict[str, Any]:
    """A symbol of GET /api/v3/exchangeInfo, with Binance's usual filters for BTC."""
    defaults: dict[str, dict[str, Any]] = {
        "PRICE_FILTER": {"minPrice": "0.01", "maxPrice": "1000000", "tickSize": "0.01000000"},
        "LOT_SIZE": {"minQty": "0.00001000", "maxQty": "9000", "stepSize": "0.00001000"},
        "MARKET_LOT_SIZE": {"minQty": "0.00000000", "maxQty": "66.3", "stepSize": "0.00000000"},
        "NOTIONAL": {"minNotional": "5.00000000", "applyMinToMarket": True},
    }
    defaults.update(filters)
    return {
        "symbol": f"{base}{quote}",
        "status": "TRADING",
        "baseAsset": base,
        "quoteAsset": quote,
        "orderTypes": ["LIMIT", "LIMIT_MAKER", "MARKET", "STOP_LOSS", "STOP_LOSS_LIMIT"],
        "ocoAllowed": True,
        "isSpotTradingAllowed": True,
        "filters": [{"filterType": name, **values} for name, values in defaults.items()],
    }


def book_ticker(symbol: str, bid: str, ask: str) -> dict[str, Any]:
    """GET /api/v3/ticker/bookTicker for one symbol."""
    return {
        "symbol": symbol,
        "bidPrice": bid,
        "bidQty": "1.50000000",
        "askPrice": ask,
        "askQty": "2.00000000",
    }
