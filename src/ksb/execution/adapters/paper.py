"""Paper trading: the simulator executes the orders on Binance's live prices.

Rules and best bid/ask come from Binance's public market data, without keys.
Every request first refreshes the price of its symbol, so resting stops and
take profits react to the real market. They are checked only when the engine
asks (every few seconds): a spike shorter than that is missed, and a stop fills
at the bid of that moment, as a stop-market order would. Fills assume the whole
quantity is available at the best price, which holds for small orders only.

Balances and orders are saved to a JSON file after every change, so paper
trading survives restarts. Only the engine process uses this adapter; the
guardian gets ``PaperGuardianVenue``, which only reads prices.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from ksb.core.enums import Timeframe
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
from ksb.sim.exchange import ACTIVE, SimExchange

VENUE = "paper"


class MarketData(Protocol):
    """Public rules, prices and bars (``BinanceAdapter.market_data``)."""

    def load_rules(self, symbols: Sequence[str]) -> dict[str, SymbolRules]: ...

    def fetch_quote(self, symbol: str) -> Quote: ...

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]: ...


class PaperAdapter(BrokerAdapter):
    def __init__(
        self,
        *,
        market: MarketData,
        clock: Clock,
        state_path: Path,
        initial_balance: Decimal,
        quote_asset: str,
        fee_rate: Decimal,
    ) -> None:
        self.venue = VENUE
        self.market = market
        self.state_path = state_path
        self.sim = SimExchange(clock, fee_rate=fee_rate, venue=VENUE)
        if state_path.exists():
            self.sim.load_state(json.loads(state_path.read_text(encoding="utf-8")))
            self._saved = self._state()
        else:
            self.sim.set_balance(quote_asset, initial_balance)
            self._saved = ""
            self._save_if_changed()

    def load_rules(self, symbols: Sequence[str]) -> dict[str, SymbolRules]:
        rules = self.market.load_rules(symbols)
        self.sim.rules.update(rules)
        return rules

    def fetch_quote(self, symbol: str) -> Quote:
        quote = self.market.fetch_quote(symbol)
        if symbol in self.sim.rules:
            self.sim.set_quote(symbol, quote.bid, quote.ask)
            self._save_if_changed()
        return quote

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]:
        return self.market.fetch_candles(symbol, timeframe, start=start, limit=limit)

    def fetch_balances(self) -> dict[str, Balance]:
        self._refresh(self._active_symbols())
        return self.sim.fetch_balances()

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        self._refresh_before_order(request.symbol)
        try:
            return self.sim.place_order(request)
        finally:
            self._save_if_changed()

    def place_oco(self, request: OcoRequest) -> tuple[OrderSnapshot, OrderSnapshot]:
        self._refresh_before_order(request.symbol)
        try:
            return self.sim.place_oco(request)
        finally:
            self._save_if_changed()

    def fetch_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        self._refresh([symbol])
        return self.sim.fetch_order(symbol, client_order_id)

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        self._refresh([symbol])
        try:
            return self.sim.cancel_order(symbol, client_order_id)
        finally:
            self._save_if_changed()

    def cancel_order_list(self, symbol: str, list_client_order_id: str) -> list[OrderSnapshot]:
        self._refresh([symbol])
        try:
            return self.sim.cancel_order_list(symbol, list_client_order_id)
        finally:
            self._save_if_changed()

    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]:
        self._refresh(self._active_symbols() if symbol is None else [symbol])
        return self.sim.fetch_open_orders(symbol)

    def fetch_order_trades(self, symbol: str, exchange_order_id: str) -> list[ExecutedTrade]:
        return self.sim.fetch_order_trades(symbol, exchange_order_id)

    # ------------------------------------------------------------------ internals

    def _refresh_before_order(self, symbol: str) -> None:
        """An order executes at the current price, or is not sent at all."""
        try:
            self._refresh([symbol])
        except ExchangeError:
            # Nothing was sent: certain, and temporary (as during an exchange cooldown).
            raise OrderRejected(
                f"not sent: no price for {symbol}", reason=RejectReason.RATE_LIMIT
            ) from None

    def _refresh(self, symbols: Iterable[str]) -> None:
        """New prices for ``symbols``: resting stops and take profits react to them."""
        for symbol in sorted(set(symbols)):
            if symbol in self.sim.rules:
                quote = self.market.fetch_quote(symbol)
                self.sim.set_quote(symbol, quote.bid, quote.ask)
        self._save_if_changed()

    def _active_symbols(self) -> set[str]:
        return {order.symbol for order in self.sim.orders if order.status in ACTIVE}

    def _state(self) -> str:
        return json.dumps(self.sim.to_state(), sort_keys=True)

    def _save_if_changed(self) -> None:
        state = self._state()
        if state == self._saved:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_name(self.state_path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(state)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.state_path)
        self._saved = state


class PaperGuardianVenue:
    """The guardian's view of paper trading: prices only.

    The simulated orders live in the engine process, and in paper mode no entry
    ever rests on the book (entries are IOC), so there is nothing to cancel.
    """

    def __init__(self, market: MarketData) -> None:
        self.market = market

    def fetch_quote(self, symbol: str) -> Quote:
        return self.market.fetch_quote(symbol)

    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]:
        return []

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        raise OrderNotFound("paper orders live in the engine process")
