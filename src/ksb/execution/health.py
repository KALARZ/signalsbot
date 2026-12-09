"""Exchange health: circuit breaker, request cooldown, and a cache of the symbol rules."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import TypeVar

from ksb.core.enums import Timeframe
from ksb.core.timeutil import Clock
from ksb.execution.adapters.base import (
    MAX_CANDLES,
    Balance,
    BrokerAdapter,
    Candle,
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

T = TypeVar("T")
DEFAULT_RATE_LIMIT_PAUSE = 10.0
DEFAULT_BAN_PAUSE = 120.0


class ExchangeHealth:
    """Circuit breaker and cooldown.

    - After N consecutive failures the breaker opens: no new entries for a while.
      Protective orders and exits are still attempted.
    - After a 429 (rate limit) or 418 (IP ban) every request is held back until
      the time the exchange asked for has passed: insisting would extend the ban.
    """

    def __init__(self, clock: Clock, *, threshold: int, cooldown: timedelta) -> None:
        self.clock = clock
        self.threshold = threshold
        self.cooldown = cooldown
        self.consecutive_failures = 0
        self.open_until: datetime | None = None
        self.paused_until: datetime | None = None
        self.pending_alert: str | None = None

    def failure(self, *, pause_seconds: float | None = None, banned: bool = False) -> None:
        self.consecutive_failures += 1
        now = self.clock.now()
        if pause_seconds is not None:
            until = now + timedelta(seconds=pause_seconds)
            self.paused_until = max(until, self.paused_until or until)
        if banned:
            until = max(now + self.cooldown, self.paused_until or now)
            self.open_until = max(until, self.open_until or until)
            self.pending_alert = "banned"
        elif self.consecutive_failures >= self.threshold and not self.is_open():
            self.open_until = now + self.cooldown
            self.pending_alert = "errors"

    def success(self) -> None:
        self.consecutive_failures = 0

    def is_open(self) -> bool:
        """True while new entries must not be opened."""
        now = self.clock.now()
        breaker = self.open_until is not None and now < self.open_until
        return breaker or self.pause_remaining() > 0

    def pause_remaining(self) -> float:
        """Seconds left before requests may be sent again (0 when not paused)."""
        if self.paused_until is None:
            return 0.0
        return max(0.0, (self.paused_until - self.clock.now()).total_seconds())

    def take_alert(self) -> str | None:
        alert, self.pending_alert = self.pending_alert, None
        return alert


class MonitoredAdapter(BrokerAdapter):
    """Passes calls to an adapter, reports outcomes to the breaker and enforces the cooldown."""

    def __init__(self, inner: BrokerAdapter, health: ExchangeHealth) -> None:
        self.inner = inner
        self.health = health
        self.venue = inner.venue

    def _call(self, action: Callable[[], T], *, places_order: bool = False) -> T:
        wait = self.health.pause_remaining()
        if wait > 0:
            # Nothing is sent: for a new order that is a certain "not placed".
            if places_order:
                raise OrderRejected(
                    "not sent: exchange cooldown", reason=RejectReason.RATE_LIMIT, retry_after=wait
                )
            raise RateLimited("not sent: exchange cooldown", retry_after=wait)
        try:
            result = action()
        except IpBanned as exc:
            self.health.failure(pause_seconds=exc.retry_after or DEFAULT_BAN_PAUSE, banned=True)
            raise
        except RateLimited as exc:
            self.health.failure(pause_seconds=exc.retry_after or DEFAULT_RATE_LIMIT_PAUSE)
            raise
        except (ExchangeUnavailable, OrderOutcomeUnknown):
            self.health.failure()
            raise
        except OrderRejected as exc:
            if exc.reason is RejectReason.RATE_LIMIT:
                self.health.failure(pause_seconds=exc.retry_after or DEFAULT_RATE_LIMIT_PAUSE)
            else:
                self.health.success()
            raise
        except OrderNotFound:
            self.health.success()  # a definite answer: the exchange is working
            raise
        self.health.success()
        return result

    def load_rules(self, symbols: Sequence[str]) -> dict[str, SymbolRules]:
        return self._call(lambda: self.inner.load_rules(symbols))

    def fetch_quote(self, symbol: str) -> Quote:
        return self._call(lambda: self.inner.fetch_quote(symbol))

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]:
        return self._call(
            lambda: self.inner.fetch_candles(symbol, timeframe, start=start, limit=limit)
        )

    def fetch_balances(self) -> dict[str, Balance]:
        return self._call(self.inner.fetch_balances)

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        return self._call(lambda: self.inner.place_order(request), places_order=True)

    def place_oco(self, request: OcoRequest) -> tuple[OrderSnapshot, OrderSnapshot]:
        return self._call(lambda: self.inner.place_oco(request), places_order=True)

    def fetch_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        return self._call(lambda: self.inner.fetch_order(symbol, client_order_id))

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderSnapshot:
        return self._call(lambda: self.inner.cancel_order(symbol, client_order_id))

    def cancel_order_list(self, symbol: str, list_client_order_id: str) -> list[OrderSnapshot]:
        return self._call(lambda: self.inner.cancel_order_list(symbol, list_client_order_id))

    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]:
        return self._call(lambda: self.inner.fetch_open_orders(symbol))

    def fetch_order_trades(self, symbol: str, exchange_order_id: str) -> list[ExecutedTrade]:
        return self._call(lambda: self.inner.fetch_order_trades(symbol, exchange_order_id))


class RulesBook:
    """Cache of symbol rules.

    ``get`` reads the cache and goes to the exchange only for a symbol never
    loaded, so it is safe inside a database transaction. ``refresh_if_stale``
    (called between operations) reloads the rules every hour, or sooner after
    ``mark_stale``; if the reload fails the previous copy stays in use.
    """

    def __init__(
        self,
        adapter: BrokerAdapter,
        symbols: Sequence[str],
        clock: Clock,
        *,
        ttl: timedelta = timedelta(hours=1),
    ) -> None:
        self.adapter = adapter
        self.symbols = set(symbols)
        self.clock = clock
        self.ttl = ttl
        self._rules: dict[str, SymbolRules] = {}
        self._loaded_at: datetime | None = None

    def get(self, symbol: str) -> SymbolRules:
        if symbol not in self._rules:
            self.symbols.add(symbol)
            self._load()
        if symbol not in self._rules:
            raise KeyError(f"no trading rules for {symbol}")
        return self._rules[symbol]

    def refresh_if_stale(self, extra_symbols: Iterable[str] = ()) -> None:
        """Reload when older than the TTL, or when a symbol is missing. Never raises on failure."""
        self.symbols.update(extra_symbols)
        missing = self.symbols - set(self._rules)
        stale = self._loaded_at is None or self.clock.now() - self._loaded_at >= self.ttl
        if stale or missing:
            try:
                self._load()
            except ExchangeUnavailable:
                if not self._rules:
                    raise

    def missing(self, symbols: Iterable[str]) -> list[str]:
        """Symbols without rules in the cache (never loaded, or not listed by the exchange)."""
        return sorted(set(symbols) - set(self._rules))

    def mark_stale(self) -> None:
        """Reload at the next ``refresh_if_stale`` (e.g. after a filter rejection)."""
        self._loaded_at = None

    def _load(self) -> None:
        self._rules.update(self.adapter.load_rules(sorted(self.symbols)))
        self._loaded_at = self.clock.now()
