"""Exercise the Binance adapter on the spot testnet with real orders (play money).

Run it from the VPS or a PC (Binance answers 451 from some cloud regions). The
testnet keys come from the unlocked secrets (``KSB_UNLOCK_DIR``, as in Docker:
see docs/INSTALL.md) or, in development, from the environment:

    export KSB_BINANCE_TESTNET_API_KEY=...
    export KSB_BINANCE_TESTNET_API_SECRET=...
    python scripts/testnet_smoke.py [--symbol BTC/USDT] [--config config/settings.yaml]

Only testnet.binance.vision and the testnet keys are used: the real account's
keys are never read. It buys about 20 USDT of the symbol, places and cancels a
stop and two OCOs, checks the refusals the engine relies on, sells back what it
bought and cancels anything left. The output (in Italian) ends with a summary
to paste back.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from decimal import ROUND_UP, Decimal
from typing import Any

from ksb.config.settings import load_settings
from ksb.core.enums import Mode, OrderRole, OrderSide, OrderStatus, OrderType, TimeInForce
from ksb.core.ids import client_order_id, new_ulid, order_list_id, parse_client_order_id
from ksb.core.numbers import canonical_str, floor_to_step
from ksb.core.timeutil import SystemClock
from ksb.execution.adapters.base import (
    BrokerAdapter,
    ExchangeError,
    OcoRequest,
    OrderNotFound,
    OrderOutcomeUnknown,
    OrderRejected,
    OrderRequest,
    OrderSnapshot,
    RejectReason,
    SymbolRules,
)
from ksb.execution.adapters.binance import BinanceAdapter
from ksb.observability.logging import configure_logging
from ksb.security import unlocked
from ksb.security.vault import SecretsError

TESTNET_URL = "https://testnet.binance.vision/"
DEFAULT_SYMBOL = "BTC/USDT"
DEFAULT_NOTIONAL = Decimal("20")
FAR = Decimal("0.10")  # protective prices 10% away from the market: they never trigger here
CLOCK_DRIFT_MS = 120_000


class Abort(Exception):
    """A step the next ones depend on failed."""


class Report:
    def __init__(self, write: Callable[[str], None] = print) -> None:
        self.write = write
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, ok, detail))
        self.write(f"{'OK' if ok else 'KO'}  {name}" + (f": {detail}" if detail else ""))
        return ok

    def note(self, text: str) -> None:
        self.write(f"    {text}")

    @property
    def failures(self) -> list[str]:
        return [name for name, ok, _ in self.results if not ok]


def ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_UP) * step


def new_id(role: OrderRole, ulid: str | None = None) -> str:
    return client_order_id(Mode.TESTNET, role, ulid)


class Smoke:
    def __init__(
        self,
        adapter: BrokerAdapter,
        symbol: str,
        report: Report,
        *,
        notional: Decimal = DEFAULT_NOTIONAL,
        drift_clock: Callable[[int], None] | None = None,
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        self.adapter = adapter
        self.symbol = symbol
        self.report = report
        self.notional = notional
        self.drift_clock = drift_clock
        self.pause = pause
        self.resting: list[str] = []  # our orders that may still be on the book
        self.lists: list[str] = []
        self.bought = Decimal(0)  # base bought by this run and not sold yet, net of fees
        self.rules: SymbolRules
        self.entry: OrderSnapshot

    # ------------------------------------------------------------------ run

    def run(self) -> bool:
        steps = [
            self.check_rules,
            self.check_account,
            self.buy,
            self.look_up_the_buy,
            self.single_stop,
            self.oco_cancelled_as_a_list,
            self.oco_cancelled_by_one_leg,
            self.refusals_while_holding,
            self.sell_back,
            self.refusals,
            self.clock_drift,
        ]
        try:
            for step in steps:
                step()
        except Abort as exc:
            self.report.check("prova interrotta", False, str(exc))
        except ExchangeError as exc:
            self.report.check("prova interrotta", False, f"{type(exc).__name__}: {exc}")
        finally:
            self.clean_up()
        return not self.report.failures

    # ------------------------------------------------------------------ steps

    def check_rules(self) -> None:
        rules = self.adapter.load_rules([self.symbol]).get(self.symbol)
        if rules is None:
            raise Abort(f"{self.symbol} non è quotato sul testnet: prova con --symbol BTC/USDT")
        self.rules = rules
        self.report.check(
            "regole del simbolo",
            rules.trading,
            f"tick {rules.tick_size}, passo {rules.step_size}, minimo {rules.min_qty}, "
            f"nozionale minimo {rules.min_notional}, "
            f"stop a mercato {yes_no(rules.stop_market_allowed)}, OCO {yes_no(rules.oco_allowed)}",
        )
        if not rules.trading:
            raise Abort(f"{self.symbol} non è negoziabile ora")
        quote = self.adapter.fetch_quote(self.symbol)
        self.report.check("prezzo", quote.bid > 0, f"denaro {quote.bid}, lettera {quote.ask}")

    def check_account(self) -> None:
        balances = self.adapter.fetch_balances()
        free = balances[self.rules.quote].free if self.rules.quote in balances else Decimal(0)
        needed = self.entry_notional() * Decimal("1.1")
        self.report.check(
            "saldo del conto",
            free >= needed,
            f"{free} {self.rules.quote} liberi, servono {canonical_str(needed)}",
        )
        if free < needed:
            raise Abort(f"saldo {self.rules.quote} insufficiente sul testnet")
        ours = [o for o in self.adapter.fetch_open_orders() if is_ours(o.client_order_id)]
        self.report.check(
            "nessun ordine del bot già aperto sul testnet",
            not ours,
            ", ".join(f"{o.symbol} {o.client_order_id}" for o in ours),
        )

    def buy(self) -> None:
        rules = self.rules
        quote = self.adapter.fetch_quote(self.symbol)
        quantity = max(
            ceil_to_step(self.entry_notional() / quote.ask, rules.step_size), rules.min_qty
        )
        limit = ceil_to_step(quote.ask * Decimal("1.005"), rules.tick_size)
        request = OrderRequest(
            client_order_id=new_id(OrderRole.ENTRY),
            symbol=self.symbol,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=quantity,
            price=limit,
            time_in_force=TimeInForce.IOC,
        )
        snapshot = self.place(request)
        fees = sum((t.fee for t in snapshot.trades if t.fee_asset == rules.base), Decimal(0))
        self.bought = snapshot.filled_quantity - fees
        self.entry = snapshot
        paid = ", ".join(f"{canonical_str(t.fee)} {t.fee_asset}" for t in snapshot.trades)
        detail = (
            f"{snapshot.status.value}, {snapshot.filled_quantity} di {quantity} "
            f"per {canonical_str(snapshot.cumulative_quote)} {rules.quote}, "
            f"{len(snapshot.trades)} esecuzioni, commissioni {paid or '-'}"
        )
        self.report.check(
            "acquisto LIMIT IOC",
            snapshot.status is OrderStatus.FILLED and bool(snapshot.trades),
            detail,
        )
        if snapshot.filled_quantity == 0:
            raise Abort("l'acquisto non è stato eseguito")

    def look_up_the_buy(self) -> None:
        found = self.adapter.fetch_order(self.symbol, self.entry.client_order_id)
        self.report.check(
            "ricerca dell'ordine per client id",
            (found.exchange_order_id, found.status, found.filled_quantity)
            == (self.entry.exchange_order_id, self.entry.status, self.entry.filled_quantity),
            f"{found.status.value}, {found.filled_quantity}",
        )
        trades = self.adapter.fetch_order_trades(self.symbol, self.entry.exchange_order_id)
        self.report.check(
            "esecuzioni dell'ordine",
            sum((t.quantity for t in trades), Decimal(0)) == self.entry.filled_quantity,
            f"{len(trades)} esecuzioni, commissioni in {sorted({t.fee_asset for t in trades})}",
        )

    def single_stop(self) -> None:
        quantity = self.sellable()
        quote = self.adapter.fetch_quote(self.symbol)
        stop, limit = self.stop_prices(quote.bid)
        request = OrderRequest(
            client_order_id=new_id(OrderRole.STOP_LOSS),
            symbol=self.symbol,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_LOSS if limit is None else OrderType.STOP_LOSS_LIMIT,
            quantity=quantity,
            price=limit,
            stop_price=stop,
            time_in_force=None if limit is None else TimeInForce.GTC,
        )
        placed = self.place(request)
        self.report.check(
            f"stop {request.order_type.value} sul book",
            placed.status is OrderStatus.OPEN and placed.stop_price == stop,
            f"{placed.status.value}, stop {placed.stop_price}, quantità {placed.quantity}",
        )
        on_symbol = {o.client_order_id for o in self.adapter.fetch_open_orders(self.symbol)}
        everywhere = {o.client_order_id for o in self.adapter.fetch_open_orders()}
        self.report.check(
            "ordini aperti (simbolo e intero conto)",
            request.client_order_id in on_symbol and request.client_order_id in everywhere,
        )
        cancelled = self.adapter.cancel_order(self.symbol, request.client_order_id)
        if request.client_order_id in self.resting:
            self.resting.remove(request.client_order_id)
        self.report.check(
            "cancellazione dello stop",
            cancelled.status is OrderStatus.CANCELED
            and cancelled.client_order_id == request.client_order_id,
            cancelled.status.value,
        )

    def oco_cancelled_as_a_list(self) -> None:
        if not self.rules.oco_allowed:
            self.report.check("OCO", False, "OCO non consentiti sul simbolo")
            return
        request = self.oco_request()
        take_profit, stop = self.place_oco(request)
        self.report.check(
            "OCO take profit + stop sul book",
            take_profit.status is OrderStatus.OPEN
            and stop.status is OrderStatus.OPEN
            and take_profit.list_client_order_id == request.list_client_order_id
            and stop.list_client_order_id == request.list_client_order_id,
            f"take profit {take_profit.price} ({take_profit.order_type.value}), "
            f"stop {stop.stop_price} ({stop.order_type.value})",
        )
        leg = self.adapter.fetch_order(self.symbol, request.stop_client_order_id)
        self.report.check(
            "ricerca di una gamba dell'OCO",
            leg.list_client_order_id == request.list_client_order_id,
            f"lista {leg.list_client_order_id}",
        )
        legs = self.adapter.cancel_order_list(self.symbol, request.list_client_order_id)
        self.forget(request)
        self.report.check(
            "cancellazione dell'OCO come lista",
            len(legs) == 2 and all(o.status is OrderStatus.CANCELED for o in legs),
            ", ".join(f"{o.client_order_id} {o.status.value}" for o in legs),
        )

    def oco_cancelled_by_one_leg(self) -> None:
        if not self.rules.oco_allowed:
            return
        request = self.oco_request()
        self.place_oco(request)
        cancelled = self.adapter.cancel_order(self.symbol, request.stop_client_order_id)
        other = self.adapter.fetch_order(self.symbol, request.take_profit_client_order_id)
        self.forget(request)
        self.report.check(
            "cancellare una gamba cancella tutto l'OCO",
            cancelled.status is OrderStatus.CANCELED
            and cancelled.client_order_id == request.stop_client_order_id
            and other.status is OrderStatus.CANCELED,
            f"stop {cancelled.status.value}, take profit {other.status.value}",
        )

    def refusals_while_holding(self) -> None:
        quantity = self.sellable()
        quote = self.adapter.fetch_quote(self.symbol)
        tick = self.rules.tick_size
        above = ceil_to_step(quote.ask * Decimal("1.01"), tick)
        stop_type = (
            OrderType.STOP_LOSS if self.rules.stop_market_allowed else OrderType.STOP_LOSS_LIMIT
        )
        self.expect_refusal(
            "stop già superato dal prezzo",
            OrderRequest(
                client_order_id=new_id(OrderRole.STOP_LOSS),
                symbol=self.symbol,
                side=OrderSide.SELL,
                order_type=stop_type,
                quantity=quantity,
                stop_price=above,
                price=None if self.rules.stop_market_allowed else above,
                time_in_force=None if self.rules.stop_market_allowed else TimeInForce.GTC,
            ),
            RejectReason.WOULD_TRIGGER_IMMEDIATELY,
        )
        self.expect_refusal(
            "take profit LIMIT_MAKER che verrebbe eseguito subito",
            OrderRequest(
                client_order_id=new_id(OrderRole.TAKE_PROFIT),
                symbol=self.symbol,
                side=OrderSide.SELL,
                order_type=OrderType.LIMIT_MAKER,
                quantity=quantity,
                price=floor_to_step(quote.bid, tick),
            ),
            RejectReason.WOULD_MATCH_IMMEDIATELY,
        )

    def sell_back(self) -> None:
        sold = self.sell(self.sellable())
        self.report.check(
            "vendita LIMIT IOC di quanto comprato",
            sold.status is OrderStatus.FILLED,
            f"{sold.status.value}, {sold.filled_quantity} per {sold.cumulative_quote} "
            f"{self.rules.quote}",
        )

    def refusals(self) -> None:
        rules = self.rules
        quote = self.adapter.fetch_quote(self.symbol)
        low = floor_to_step(quote.bid * Decimal("0.8"), rules.tick_size)  # an IOC there never fills
        balances = self.adapter.fetch_balances()
        free = balances[rules.quote].free if rules.quote in balances else Decimal(0)
        too_much = floor_to_step(free * 3 / low, rules.step_size)
        if too_much <= rules.max_qty:
            self.expect_refusal(
                "saldo insufficiente",
                self.buy_request(too_much, low),
                RejectReason.INSUFFICIENT_BALANCE,
            )
        else:
            self.report.note("saldo insufficiente: saltato, il saldo del testnet è troppo alto")
        tiny = max(rules.step_size, rules.min_qty)
        if tiny * low < rules.min_notional:
            self.expect_refusal(
                "sotto il nozionale minimo", self.buy_request(tiny, low), RejectReason.FILTER
            )
        self.expect_not_found(
            "ricerca di un ordine inesistente",
            lambda: self.adapter.fetch_order(self.symbol, new_id(OrderRole.ENTRY)),
        )
        self.expect_not_found(
            "cancellazione di un ordine inesistente",
            lambda: self.adapter.cancel_order(self.symbol, new_id(OrderRole.STOP_LOSS)),
        )
        self.expect_not_found(
            "cancellazione di un OCO inesistente",
            lambda: self.adapter.cancel_order_list(
                self.symbol, order_list_id(Mode.TESTNET, new_ulid())
            ),
        )

    def clock_drift(self) -> None:
        if self.drift_clock is None:
            return
        self.drift_clock(CLOCK_DRIFT_MS)
        balances = self.adapter.fetch_balances()
        self.report.check(
            "lettura con l'orologio sfasato: risincronizzato e ripetuto", bool(balances)
        )
        self.drift_clock(CLOCK_DRIFT_MS)
        quote = self.adapter.fetch_quote(self.symbol)
        low = floor_to_step(quote.bid * Decimal("0.8"), self.rules.tick_size)
        quantity = ceil_to_step(self.rules.min_notional * 2 / low, self.rules.step_size)
        self.expect_refusal(
            "ordine con l'orologio sfasato: rifiutato, non ripetuto",
            self.buy_request(quantity, low),
            RejectReason.CLOCK,
        )
        again = self.place(self.buy_request(quantity, low))
        self.report.check(
            "ordine dopo la risincronizzazione",
            again.status in (OrderStatus.EXPIRED, OrderStatus.CANCELED),
            f"{again.status.value} (IOC sotto il mercato)",
        )

    # ------------------------------------------------------------------ clean up

    def clean_up(self) -> None:
        for list_id in list(self.lists):
            self.cancel_left_over(list_id, self.adapter.cancel_order_list)
        for client_id in list(self.resting):
            self.cancel_left_over(client_id, self.adapter.cancel_order)
        try:
            left = self.sellable()
        except Abort:
            left = Decimal(0)
        if left > 0:
            try:
                sold = self.sell(left)
                self.report.note(f"pulizia: rivenduti {sold.filled_quantity} {self.rules.base}")
            except ExchangeError as exc:
                self.report.check("pulizia", False, f"vendita non riuscita: {exc}")
        try:
            ours = [
                o for o in self.adapter.fetch_open_orders(self.symbol) if is_ours(o.client_order_id)
            ]
        except (ExchangeError, AttributeError):
            return
        self.report.check(
            "nessun ordine del bot lasciato aperto",
            not ours,
            ", ".join(o.client_order_id for o in ours),
        )

    def cancel_left_over(self, client_id: str, cancel: Callable[[str, str], object]) -> None:
        try:
            cancel(self.symbol, client_id)
            self.report.note(f"pulizia: cancellato {client_id}")
        except OrderNotFound:
            pass  # already gone
        except ExchangeError as exc:
            self.report.check("pulizia", False, f"{client_id} non cancellato: {exc}")

    # ------------------------------------------------------------------ helpers

    def entry_notional(self) -> Decimal:
        return max(self.notional, self.rules.min_notional * 2)

    def sellable(self) -> Decimal:
        rules = getattr(self, "rules", None)
        if rules is None or self.bought <= 0:
            return Decimal(0)
        quantity = floor_to_step(self.bought, rules.step_size)
        if quantity < rules.min_qty:
            raise Abort(f"quantità comprata troppo piccola da rivendere: {self.bought}")
        return quantity

    def stop_prices(self, bid: Decimal) -> tuple[Decimal, Decimal | None]:
        stop = floor_to_step(bid * (1 - FAR), self.rules.tick_size)
        if self.rules.stop_market_allowed:
            return stop, None
        return stop, floor_to_step(stop * Decimal("0.99"), self.rules.tick_size)

    def oco_request(self) -> OcoRequest:
        quote = self.adapter.fetch_quote(self.symbol)
        stop, limit = self.stop_prices(quote.bid)
        ulid = new_ulid()
        return OcoRequest(
            list_client_order_id=order_list_id(Mode.TESTNET, ulid),
            symbol=self.symbol,
            quantity=self.sellable(),
            take_profit_client_order_id=new_id(OrderRole.TAKE_PROFIT, ulid),
            take_profit_price=ceil_to_step(quote.ask * (1 + FAR), self.rules.tick_size),
            stop_client_order_id=new_id(OrderRole.STOP_LOSS, ulid),
            stop_price=stop,
            stop_limit_price=limit,
        )

    def buy_request(self, quantity: Decimal, price: Decimal) -> OrderRequest:
        return OrderRequest(
            client_order_id=new_id(OrderRole.ENTRY),
            symbol=self.symbol,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=quantity,
            price=price,
            time_in_force=TimeInForce.IOC,
        )

    def sell(self, quantity: Decimal) -> OrderSnapshot:
        quote = self.adapter.fetch_quote(self.symbol)
        sold = self.place(
            OrderRequest(
                client_order_id=new_id(OrderRole.EXIT),
                symbol=self.symbol,
                side=OrderSide.SELL,
                order_type=OrderType.LIMIT,
                quantity=quantity,
                price=floor_to_step(quote.bid * Decimal("0.995"), self.rules.tick_size),
                time_in_force=TimeInForce.IOC,
            )
        )
        fees = sum((t.fee for t in sold.trades if t.fee_asset == self.rules.base), Decimal(0))
        self.bought -= sold.filled_quantity + fees
        return sold

    def place(self, request: OrderRequest) -> OrderSnapshot:
        """Place an order; after a lost answer, look it up as the engine does."""
        try:
            snapshot = self.adapter.place_order(request)
        except OrderOutcomeUnknown as exc:
            self.report.note(f"risposta persa ({exc}): cerco l'ordine per client id")
            self.pause(2)
            snapshot = self.adapter.fetch_order(request.symbol, request.client_order_id)
        if snapshot.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED):
            self.resting.append(request.client_order_id)
        return snapshot

    def place_oco(self, request: OcoRequest) -> tuple[OrderSnapshot, OrderSnapshot]:
        self.lists.append(request.list_client_order_id)
        return self.adapter.place_oco(request)

    def forget(self, request: OcoRequest) -> None:
        self.lists.remove(request.list_client_order_id)

    def expect_refusal(self, name: str, request: OrderRequest, reason: RejectReason) -> None:
        try:
            placed = self.place(request)
        except OrderRejected as exc:
            self.report.check(name, exc.reason is reason, f"{exc.reason.value}: {exc}")
            return
        except ExchangeError as exc:
            self.report.check(name, False, f"{type(exc).__name__}: {exc}")
            return
        self.report.check(name, False, f"accettato invece che rifiutato ({placed.status.value})")

    def expect_not_found(self, name: str, action: Callable[[], Any]) -> None:
        try:
            action()
        except OrderNotFound as exc:
            self.report.check(name, True, f"OrderNotFound: {exc}")
        except ExchangeError as exc:
            self.report.check(name, False, f"{type(exc).__name__}: {exc}")
        else:
            self.report.check(name, False, "nessun errore")


def yes_no(value: bool) -> str:
    return "sì" if value else "no"


def is_ours(client_id: str) -> bool:
    parsed = parse_client_order_id(client_id)
    return parsed is not None and parsed.mode is Mode.TESTNET


# ---------------------------------------------------------------------- entry point


def testnet_adapter(key: str, secret: str, quote_asset: str) -> BinanceAdapter:
    adapter = BinanceAdapter(
        api_key=key, api_secret=secret, testnet=True, quote_asset=quote_asset, clock=SystemClock()
    )
    private_url = str(adapter._client.urls["api"]["private"])
    if not private_url.startswith(TESTNET_URL):  # never the real exchange
        raise SystemExit(f"URL inattesa per il testnet: {private_url}")
    return adapter


def drift(adapter: BinanceAdapter) -> Callable[[int], None]:
    def shift(milliseconds: int) -> None:
        # Our timestamps run ``milliseconds`` ahead of Binance until the adapter resyncs.
        adapter._client.options["timeDifference"] = -milliseconds

    return shift


def check_basket(adapter: BrokerAdapter, config: str, report: Report) -> None:
    settings = load_settings(config)
    listed = adapter.load_rules(settings.symbols)
    missing = [s for s in settings.symbols if s not in listed]
    report.check(
        f"paniere di {config} quotato sul testnet",
        not missing,
        "mancano: " + ", ".join(missing) if missing else ", ".join(settings.symbols),
    )
    if missing:
        alternatives = [f"{s.split('/')[0]}/USDT" for s in missing]
        found = adapter.load_rules(alternatives)
        report.note("in USDT esistono: " + (", ".join(found) or "nessuno"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prova dell'adapter Binance sul testnet spot")
    parser.add_argument("--symbol", default=DEFAULT_SYMBOL)
    parser.add_argument(
        "--notional", default=str(DEFAULT_NOTIONAL), help="valore dell'acquisto di prova"
    )
    parser.add_argument("--config", help="controlla anche che il paniere sia quotato sul testnet")
    args = parser.parse_args(argv)

    try:
        values = unlocked.raw_values("cli")
    except SecretsError as exc:
        print(f"Errore nei segreti: {exc}", file=sys.stderr)
        return 2
    key = values.get("KSB_BINANCE_TESTNET_API_KEY")
    secret = values.get("KSB_BINANCE_TESTNET_API_SECRET")
    if not key or not secret:
        print(
            "Mancano KSB_BINANCE_TESTNET_API_KEY e KSB_BINANCE_TESTNET_API_SECRET "
            "(ksb secrets set, poi ksb unlock; in sviluppo: variabili d'ambiente)",
            file=sys.stderr,
        )
        return 2
    configure_logging(level="WARNING", secrets=[key, secret])
    if "/" not in args.symbol:
        print("Il simbolo va scritto come BASE/QUOTE, es. BTC/USDT", file=sys.stderr)
        return 2
    adapter = testnet_adapter(key, secret, args.symbol.split("/")[1])
    report = Report(lambda line: print(line, flush=True))
    print(f"Binance spot testnet · {args.symbol} · {SystemClock().now():%Y-%m-%d %H:%M:%S} UTC")
    if args.config:
        try:
            check_basket(adapter, args.config, report)
        except ExchangeError as exc:
            report.check("paniere", False, f"{type(exc).__name__}: {exc}")
    smoke = Smoke(
        adapter, args.symbol, report, notional=Decimal(args.notional), drift_clock=drift(adapter)
    )
    smoke.run()
    failures = report.failures
    print()
    print(f"Riepilogo: {len(report.results)} controlli, {len(failures)} falliti.")
    for name in failures:
        print(f"  KO {name}")
    print("Incolla questo output nella chat.")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
