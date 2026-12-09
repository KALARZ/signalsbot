"""The testnet smoke test, run against the simulator: its checks, its report, its clean-up."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from scripts import testnet_smoke as smoke

from ksb.config.settings import load_settings
from ksb.core.enums import OrderType
from ksb.execution.adapters.base import (
    ExchangeUnavailable,
    OrderRejected,
    OrderRequest,
    OrderSnapshot,
    RejectReason,
)
from ksb.sim.exchange import SimExchange
from tests.support import factories
from tests.support.clock import FakeClock

D = Decimal
SYMBOL = "BTC/USDT"
EXAMPLE_SETTINGS = Path(__file__).resolve().parents[1] / "config" / "settings.example.yaml"
BASKET = load_settings(EXAMPLE_SETTINGS).symbols
CHECKS = [
    "regole del simbolo",
    "prezzo",
    "saldo del conto",
    "nessun ordine del bot già aperto sul testnet",
    "acquisto LIMIT IOC",
    "ricerca dell'ordine per client id",
    "esecuzioni dell'ordine",
    "stop stop_loss sul book",
    "ordini aperti (simbolo e intero conto)",
    "cancellazione dello stop",
    "OCO take profit + stop sul book",
    "ricerca di una gamba dell'OCO",
    "cancellazione dell'OCO come lista",
    "cancellare una gamba cancella tutto l'OCO",
    "stop già superato dal prezzo",
    "take profit LIMIT_MAKER che verrebbe eseguito subito",
    "vendita LIMIT IOC di quanto comprato",
    "saldo insufficiente",
    "sotto il nozionale minimo",
    "ricerca di un ordine inesistente",
    "cancellazione di un ordine inesistente",
    "cancellazione di un OCO inesistente",
    "nessun ordine del bot lasciato aperto",
]


def _exchange(cls: type[SimExchange] = SimExchange, **rules: object) -> SimExchange:
    exchange = cls(FakeClock())
    exchange.add_symbol(factories.rules(SYMBOL, **rules), bid=D("89990"), ask=D("90000"))
    exchange.set_balance("USDT", D("10000"))
    return exchange


def _run(exchange: SimExchange, symbol: str = SYMBOL) -> tuple[bool, smoke.Report, list[str]]:
    lines: list[str] = []
    report = smoke.Report(lines.append)
    passed = smoke.Smoke(exchange, symbol, report, pause=lambda _: None).run()
    return passed, report, lines


def _left_behind(exchange: SimExchange) -> tuple[list[str], Decimal]:
    open_ids = [o.client_order_id for o in exchange.fetch_open_orders()]
    return open_ids, exchange.free["BTC"] + exchange.locked["BTC"]


def test_every_check_passes_where_the_exchange_behaves_like_binance() -> None:
    exchange = _exchange()

    passed, report, lines = _run(exchange)

    assert passed, "\n".join(lines)
    assert [name for name, _, _ in report.results] == CHECKS
    open_ids, btc = _left_behind(exchange)
    assert open_ids == [] and btc < D("0.00001")  # only dust below the lot step is left


def test_stop_limits_are_used_where_stop_market_orders_are_not_allowed() -> None:
    types = frozenset({"LIMIT", "LIMIT_MAKER", "MARKET", "STOP_LOSS_LIMIT"})
    exchange = _exchange(order_types=types)

    passed, report, lines = _run(exchange)

    assert passed, "\n".join(lines)
    assert "stop stop_loss_limit sul book" in [name for name, _, _ in report.results]


class Misclassifies(SimExchange):
    """Refuses a maker order that would match with the wrong reason."""

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        if request.order_type is OrderType.LIMIT_MAKER:
            raise OrderRejected("Market is closed.", reason=RejectReason.OTHER, code=-2010)
        return super().place_order(request)


def test_a_wrong_answer_is_reported_and_the_run_goes_on() -> None:
    exchange = _exchange(Misclassifies)

    passed, report, _ = _run(exchange)

    assert not passed
    assert report.failures == ["take profit LIMIT_MAKER che verrebbe eseguito subito"]
    assert _left_behind(exchange)[0] == []


class CancelFailsOnce(SimExchange):
    """The first cancel of an OCO gets no answer, as in a network failure."""

    failed = False

    def cancel_order_list(self, symbol: str, list_client_order_id: str) -> list[OrderSnapshot]:
        if not self.failed:
            self.failed = True
            raise ExchangeUnavailable("read timed out")
        return super().cancel_order_list(symbol, list_client_order_id)


def test_an_interrupted_run_still_cleans_up_orders_and_coins() -> None:
    exchange = _exchange(CancelFailsOnce)

    passed, report, lines = _run(exchange)

    assert not passed and "prova interrotta" in report.failures
    assert any("pulizia: cancellato" in line for line in lines)
    assert any("pulizia: rivenduti" in line for line in lines)
    open_ids, btc = _left_behind(exchange)
    assert open_ids == [] and btc < D("0.00001")
    assert report.results[-1][:2] == ("nessun ordine del bot lasciato aperto", True)


def test_a_symbol_missing_from_the_testnet_stops_before_any_order() -> None:
    exchange = _exchange()

    passed, report, _ = _run(exchange, "SOL/USDT")

    assert not passed and report.failures == ["prova interrotta"]
    assert exchange.orders == []


def test_the_basket_check_names_the_missing_pairs_and_their_usdt_alternatives() -> None:
    exchange = _exchange()  # BTC/USDT
    for symbol in ("BTC/USDC", "ETH/USDC", "SOL/USDT"):
        exchange.add_symbol(factories.rules(symbol), bid=D("99"), ask=D("100"))
    lines: list[str] = []
    report = smoke.Report(lines.append)

    smoke.check_basket(exchange, str(EXAMPLE_SETTINGS), report)

    missing = [s for s in BASKET if s not in ("BTC/USDC", "ETH/USDC")]
    assert "SOL/USDC" in missing and len(missing) == len(BASKET) - 2
    assert report.failures == [f"paniere di {EXAMPLE_SETTINGS} quotato sul testnet"]
    assert f"mancano: {', '.join(missing)}" in lines[0]
    assert lines[1].strip() == "in USDT esistono: SOL/USDT"


def test_the_basket_check_passes_when_every_pair_is_listed() -> None:
    exchange = _exchange()
    for symbol in BASKET:
        exchange.add_symbol(factories.rules(symbol), bid=D("99"), ask=D("100"))
    lines: list[str] = []
    report = smoke.Report(lines.append)

    smoke.check_basket(exchange, str(EXAMPLE_SETTINGS), report)

    assert report.failures == [] and len(lines) == 1
