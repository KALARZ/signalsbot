"""Paper adapter: the simulator on live prices, with its state kept across restarts."""

from __future__ import annotations

import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

import pytest

from ksb.core.enums import Mode, OrderRole, OrderSide, OrderStatus, OrderType, TimeInForce
from ksb.core.ids import client_order_id
from ksb.execution.adapters.base import (
    ExchangeUnavailable,
    OrderNotFound,
    OrderRejected,
    OrderRequest,
    Quote,
    RejectReason,
    SymbolRules,
)
from ksb.execution.adapters.paper import PaperAdapter, PaperGuardianVenue
from tests.support import factories
from tests.support.clock import FakeClock

D = Decimal
BTC = factories.BTC


class Market:
    """Binance's public data, as the tests set it."""

    def __init__(self) -> None:
        self.bid, self.ask = D("89990"), D("90000")
        self.down = False
        self.quotes = 0

    def load_rules(self, symbols: Sequence[str]) -> dict[str, SymbolRules]:
        return {s: factories.rules(s) for s in symbols}

    def fetch_quote(self, symbol: str) -> Quote:
        if self.down:
            raise ExchangeUnavailable("no answer from Binance")
        self.quotes += 1
        return Quote(symbol=symbol, bid=self.bid, ask=self.ask, ts=FakeClock().now())


def _paper(market: Market, path: Path) -> PaperAdapter:
    adapter = PaperAdapter(
        market=market,
        clock=FakeClock(),
        state_path=path,
        initial_balance=D("10000"),
        quote_asset="USDC",
        fee_rate=D("0.001"),
    )
    adapter.load_rules([BTC])
    return adapter


def _buy(quantity: str = "0.01") -> OrderRequest:
    return OrderRequest(
        client_order_id=client_order_id(Mode.PAPER, OrderRole.ENTRY),
        symbol=BTC,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=D(quantity),
        price=D("90500"),
        time_in_force=TimeInForce.IOC,
    )


def _stop(quantity: str) -> OrderRequest:
    return OrderRequest(
        client_order_id=client_order_id(Mode.PAPER, OrderRole.STOP_LOSS),
        symbol=BTC,
        side=OrderSide.SELL,
        order_type=OrderType.STOP_LOSS,
        quantity=D(quantity),
        stop_price=D("88200"),
    )


@pytest.fixture
def market() -> Market:
    return Market()


def test_a_new_paper_account_starts_with_its_balance_saved(market: Market, tmp_path: Path) -> None:
    path = tmp_path / "paper.json"

    paper = _paper(market, path)

    assert paper.fetch_balances()["USDC"].free == D("10000")
    assert json.loads(path.read_text())["free"] == {"USDC": "10000"}


def test_orders_fill_at_the_live_price(market: Market, tmp_path: Path) -> None:
    paper = _paper(market, tmp_path / "paper.json")
    market.ask = D("90100")  # the market moved since the rules were loaded

    snapshot = paper.place_order(_buy())

    assert snapshot.status is OrderStatus.FILLED
    assert snapshot.trades[0].price == D("90100")


def test_a_stop_reacts_to_the_live_price_when_the_engine_checks(
    market: Market, tmp_path: Path
) -> None:
    paper = _paper(market, tmp_path / "paper.json")
    paper.place_order(_buy())
    held = paper.fetch_balances()["BTC"].free
    stop = _stop(str(held))
    paper.place_order(stop)

    market.bid = market.ask = D("88000")
    snapshot = paper.fetch_order(BTC, stop.client_order_id)

    assert snapshot.status is OrderStatus.FILLED
    assert paper.fetch_order_trades(BTC, snapshot.exchange_order_id)[0].price == D("88000")


def test_the_account_survives_a_restart(market: Market, tmp_path: Path) -> None:
    path = tmp_path / "paper.json"
    paper = _paper(market, path)
    paper.place_order(_buy())
    stop = _stop(str(paper.fetch_balances()["BTC"].free))
    first = paper.place_order(stop)

    again = _paper(market, path)

    assert again.fetch_balances() == paper.fetch_balances()
    assert [o.client_order_id for o in again.fetch_open_orders(BTC)] == [stop.client_order_id]
    next_order = again.place_order(_buy("0.001"))
    assert int(next_order.exchange_order_id) == int(first.exchange_order_id) + 1


def test_saving_does_not_skip_order_ids(market: Market, tmp_path: Path) -> None:
    paper = _paper(market, tmp_path / "paper.json")

    first = paper.place_order(_buy("0.001"))
    paper.fetch_balances()
    second = paper.place_order(_buy("0.001"))

    assert int(second.exchange_order_id) == int(first.exchange_order_id) + 1


def test_without_a_price_an_order_is_not_sent(market: Market, tmp_path: Path) -> None:
    path = tmp_path / "paper.json"
    paper = _paper(market, path)
    before = path.read_text()
    market.down = True

    with pytest.raises(OrderRejected) as refused:
        paper.place_order(_buy())

    assert refused.value.reason is RejectReason.RATE_LIMIT  # temporary: the breaker pauses
    assert paper.sim.orders == [] and path.read_text() == before
    with pytest.raises(ExchangeUnavailable):
        paper.fetch_order(BTC, "KSB-anything")


def test_a_damaged_state_file_stops_the_start(market: Market, tmp_path: Path) -> None:
    path = tmp_path / "paper.json"
    path.write_text("{not json")

    with pytest.raises(ValueError):
        _paper(market, path)
    assert path.read_text() == "{not json"  # never replaced by a fresh account


def test_the_guardian_only_reads_prices(market: Market) -> None:
    venue = PaperGuardianVenue(market)

    assert venue.fetch_quote(BTC).bid == D("89990")
    assert venue.fetch_open_orders() == []
    with pytest.raises(OrderNotFound):
        venue.cancel_order(BTC, "KSB-anything")
