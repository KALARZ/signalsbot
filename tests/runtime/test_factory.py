"""Factory: each mode gets its own exchange and keys, engine and guardian agree on the venue.

The last test runs a paper engine built by the factory, end to end: Binance's
public data through CCXT's real client (on a fake HTTP layer), the simulator,
the whole pipeline, the stop on the book and its execution.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, select

from ksb.config.settings import Secrets, Settings
from ksb.core.enums import (
    Action,
    CloseReason,
    Mode,
    OrderRole,
    OrderStatus,
    OrderType,
    PositionStatus,
    Timeframe,
)
from ksb.db.models import Base, CapitalEvent, Order, Position
from ksb.db.session import Database
from ksb.execution.adapters.binance import MARKET_DATA_URL, BinanceAdapter
from ksb.execution.adapters.paper import PaperAdapter, PaperGuardianVenue
from ksb.execution.health import MonitoredAdapter
from ksb.runtime import admin, factory
from ksb.runtime.errors import StartupRefused
from tests.support import factories
from tests.support.clock import FakeClock
from tests.support.fake_binance import FakeBinance, book_ticker, symbol_info

D = Decimal
REAL = {"binance_api_key": "REAL-KEY", "binance_api_secret": "REAL-SECRET"}
TESTNET = {"binance_testnet_api_key": "TEST-KEY", "binance_testnet_api_secret": "TEST-SECRET"}


class Phone:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return True


def _secrets(**values: str) -> Secrets:
    return Secrets(
        database_url=SecretStr("sqlite://"), **{k: SecretStr(v) for k, v in values.items()}
    )


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    return factories.settings(
        paper={"initial_balance": "2500", "state_path": str(tmp_path / "paper" / "state.json")},
        execution={"request_timeout_seconds": 7, "recv_window_ms": 4000},
        **overrides,
    )


def _db(engine: Engine) -> Database:
    db = Database(engine)
    db.create_schema()
    return db


def test_paper_trades_on_the_simulator_with_public_prices_and_no_keys(
    engine: Engine, tmp_path: Path
) -> None:
    service = factory.build_engine(
        db=_db(engine),
        settings=_settings(tmp_path),
        secrets=_secrets(**REAL, **TESTNET),
        mode=Mode.PAPER,
        clock=FakeClock(),
    )

    adapter = service.engine.desk.adapter
    assert isinstance(adapter, MonitoredAdapter) and isinstance(adapter.inner, PaperAdapter)
    market = adapter.inner.market
    assert isinstance(market, BinanceAdapter)
    assert market._client.apiKey == "" and market._client.secret == ""
    assert market._client.urls["api"]["public"] == MARKET_DATA_URL
    assert market._client.timeout == 7000
    assert (service.venue, service.paper_capital) == ("paper", D("2500"))
    assert (tmp_path / "paper" / "state.json").exists()  # the simulated account, saved


def test_testnet_uses_the_testnet_keys_and_never_the_real_ones(
    engine: Engine, tmp_path: Path
) -> None:
    service = factory.build_engine(
        db=_db(engine),
        settings=_settings(tmp_path),
        secrets=_secrets(**REAL, **TESTNET),
        mode=Mode.TESTNET,
        clock=FakeClock(),
    )

    adapter = service.engine.desk.adapter
    assert isinstance(adapter, MonitoredAdapter)
    exchange = adapter.inner
    assert isinstance(exchange, BinanceAdapter) and exchange.testnet
    assert (exchange._client.apiKey, exchange._client.secret) == ("TEST-KEY", "TEST-SECRET")
    assert exchange._client.urls["api"]["private"].startswith("https://testnet.binance.vision/")
    assert exchange._client.timeout == 7000
    assert exchange._client.options["recvWindow"] == 4000
    assert (service.venue, service.paper_capital) == ("binance", None)


@pytest.mark.parametrize(
    "keys",
    [
        {},
        REAL,  # the real account's keys are no substitute
        {"binance_testnet_api_key": "TEST-KEY"},
        {"binance_testnet_api_secret": "TEST-SECRET"},
    ],
)
def test_testnet_without_its_keys_does_not_start(
    engine: Engine, tmp_path: Path, keys: dict[str, str]
) -> None:
    db, settings, clock = _db(engine), _settings(tmp_path), FakeClock()

    with pytest.raises(StartupRefused, match="KSB_BINANCE_TESTNET_API_KEY"):
        factory.build_engine(
            db=db, settings=settings, secrets=_secrets(**keys), mode=Mode.TESTNET, clock=clock
        )
    with pytest.raises(StartupRefused, match="KSB_BINANCE_TESTNET_API_KEY"):
        factory.build_guardian(
            db=db,
            settings=settings,
            secrets=_secrets(**keys),
            mode=Mode.TESTNET,
            clock=clock,
            alerts=Phone(),
        )


def test_live_uses_the_real_keys_and_checks_their_permissions_at_start(
    engine: Engine, tmp_path: Path
) -> None:
    db, settings, clock = _db(engine), _settings(tmp_path), FakeClock()
    secrets = _secrets(**REAL, **TESTNET)

    service = factory.build_engine(
        db=db, settings=settings, secrets=secrets, mode=Mode.LIVE, clock=clock
    )
    guardian = factory.build_guardian(
        db=db, settings=settings, secrets=secrets, mode=Mode.LIVE, clock=clock, alerts=Phone()
    )

    adapter = service.engine.desk.adapter
    assert isinstance(adapter, MonitoredAdapter)
    exchange = adapter.inner
    assert isinstance(exchange, BinanceAdapter) and not exchange.testnet
    assert (exchange._client.apiKey, exchange._client.secret) == ("REAL-KEY", "REAL-SECRET")
    assert exchange._client.urls["api"]["private"].startswith("https://api.binance.com/")
    assert exchange._client.options["recvWindow"] == 4000
    assert (service.venue, service.paper_capital) == ("binance", None)
    assert service.key_check is not None
    assert isinstance(guardian.venue, MonitoredAdapter)
    assert isinstance(guardian.venue.inner, BinanceAdapter)
    assert not guardian.venue.inner.testnet
    assert guardian.venue.inner._client.apiKey == "REAL-KEY"


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.TESTNET])
def test_only_live_checks_the_key_permissions(engine: Engine, tmp_path: Path, mode: Mode) -> None:
    service = factory.build_engine(
        db=_db(engine),
        settings=_settings(tmp_path),
        secrets=_secrets(**REAL, **TESTNET),
        mode=mode,
        clock=FakeClock(),
    )

    assert service.key_check is None


@pytest.mark.parametrize(
    "keys",
    [
        {},
        TESTNET,  # the testnet's keys are no substitute
        {"binance_api_key": "REAL-KEY"},
        {"binance_api_secret": "REAL-SECRET"},
    ],
)
def test_live_without_the_real_keys_does_not_start(
    engine: Engine, tmp_path: Path, keys: dict[str, str]
) -> None:
    db, settings, clock = _db(engine), _settings(tmp_path), FakeClock()

    with pytest.raises(StartupRefused, match="KSB_BINANCE_API_KEY"):
        factory.build_engine(
            db=db, settings=settings, secrets=_secrets(**keys), mode=Mode.LIVE, clock=clock
        )
    with pytest.raises(StartupRefused, match="KSB_BINANCE_API_KEY"):
        factory.build_guardian(
            db=db,
            settings=settings,
            secrets=_secrets(**keys),
            mode=Mode.LIVE,
            clock=clock,
            alerts=Phone(),
        )


class Account:
    """The Binance account seen by the pre-live checks."""

    def __init__(self, symbols: list[str], permissions: dict[str, Any]) -> None:
        self.symbols = symbols
        self.permissions = permissions
        self.calls: list[str] = []

    def load_rules(self, symbols: list[str]) -> dict[str, object]:
        self.calls.append("rules")
        return {symbol: object() for symbol in symbols if symbol in self.symbols}

    def fetch_balances(self) -> dict[str, object]:
        self.calls.append("balances")
        return {}

    def fetch_key_permissions(self) -> dict[str, Any]:
        self.calls.append("permissions")
        return self.permissions


SAFE_KEY = {
    "ipRestrict": True,
    "enableReading": True,
    "enableSpotAndMarginTrading": True,
    "enableWithdrawals": False,
    "enableFutures": False,
}


@pytest.mark.parametrize(
    ("permissions", "listed", "refusal"),
    [
        (SAFE_KEY, True, None),
        ({**SAFE_KEY, "enableWithdrawals": True}, True, "prelievi"),
        ({**SAFE_KEY, "ipRestrict": False}, True, "qualsiasi indirizzo IP"),
        (SAFE_KEY, False, "simboli non quotati"),
    ],
)
def test_the_switch_to_live_checks_symbols_keys_and_their_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    permissions: dict[str, Any],
    listed: bool,
    refusal: str | None,
) -> None:
    settings = _settings(tmp_path)
    symbols = list(settings.symbols) if listed else list(settings.symbols)[1:]
    account = Account(symbols, permissions)
    asked: list[Mode] = []

    def account_exchange(mode: Mode, *_args: Any) -> Account:
        asked.append(mode)
        return account

    monkeypatch.setattr(factory, "account_exchange", account_exchange)
    check = factory.mode_check(settings, _secrets(**REAL), FakeClock())

    if refusal is None:
        check(Mode.LIVE)
        assert account.calls == ["rules", "balances", "permissions"]
    else:
        with pytest.raises(StartupRefused, match=refusal):
            check(Mode.LIVE)
    assert asked == [Mode.LIVE]


def test_the_testnet_has_no_permissions_to_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path)
    account = Account(list(settings.symbols), {})
    monkeypatch.setattr(factory, "account_exchange", lambda *_args: account)

    factory.mode_check(settings, _secrets(**TESTNET), FakeClock())(Mode.TESTNET)

    assert account.calls == ["rules", "balances"]


@pytest.mark.parametrize(
    ("mode", "venue_type"),
    [(Mode.PAPER, PaperGuardianVenue), (Mode.TESTNET, MonitoredAdapter)],
)
def test_the_guardian_watches_what_the_engine_trades(
    engine: Engine, tmp_path: Path, mode: Mode, venue_type: type
) -> None:
    db, settings, clock = _db(engine), _settings(tmp_path), FakeClock()
    secrets, phone = _secrets(**TESTNET), Phone()

    guardian = factory.build_guardian(
        db=db, settings=settings, secrets=secrets, mode=mode, clock=clock, alerts=phone
    )
    service = factory.build_engine(
        db=db, settings=settings, secrets=secrets, mode=mode, clock=clock
    )

    assert (guardian.mode, guardian.venue_name) == (mode, service.venue)
    assert isinstance(guardian.venue, venue_type)
    assert guardian.alerts is phone


def test_a_database_without_tables_or_state_is_refused_with_the_fix(engine: Engine) -> None:
    db = Database(engine)
    Base.metadata.drop_all(engine)

    with pytest.raises(StartupRefused, match="ksb db upgrade"):
        factory.read_mode(db)

    Base.metadata.create_all(engine)  # tables, but no system_state row
    with pytest.raises(StartupRefused, match="ksb db upgrade"):
        factory.read_mode(db)

    db.create_schema()
    assert factory.read_mode(db) is Mode.PAPER


def test_the_api_is_built_only_when_enabled(engine: Engine, tmp_path: Path) -> None:
    db, clock = _db(engine), FakeClock()

    with pytest.raises(StartupRefused, match=r"api\.enabled"):
        factory.build_api(db=db, settings=_settings(tmp_path), secrets=_secrets(), clock=clock)

    app = factory.build_api(
        db=db, settings=_settings(tmp_path, api={"enabled": True}), secrets=_secrets(), clock=clock
    )
    assert any(getattr(route, "path", "") == "/health" for route in app.routes)


# ---------------------------------------------------------------------- end to end


def _public_market(
    binance: FakeBinance, prices: dict[str, tuple[str, str]]
) -> Callable[[Settings, Any], BinanceAdapter]:
    binance.answer(
        "GET", "/api/v3/exchangeInfo", {"symbols": [symbol_info("BTC"), symbol_info("ETH")]}
    )
    binance.answer(
        "GET",
        "/api/v3/ticker/bookTicker",
        lambda params: book_ticker(params["symbol"], *prices[params["symbol"]]),
    )

    def build(settings: Settings, clock: Any) -> BinanceAdapter:
        adapter = BinanceAdapter.market_data(quote_asset=settings.quote_asset, clock=clock)
        adapter._client.enableRateLimit = False
        adapter._client.session.mount("https://", binance)
        return adapter

    return build


def test_a_paper_engine_built_by_the_factory_trades_end_to_end(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binance = FakeBinance()
    prices = {"BTCUSDC": ("89990.00", "90000.00"), "ETHUSDC": ("2999.00", "3000.00")}
    monkeypatch.setattr(factory, "market_data", _public_market(binance, prices))
    db, clock = _db(engine), FakeClock()
    service = factory.build_engine(
        db=db, settings=_settings(tmp_path), secrets=_secrets(), mode=Mode.PAPER, clock=clock
    )
    assert service.lock.acquire()
    try:
        service.start()
        with db.transaction() as s:
            capital = s.scalars(select(CapitalEvent.amount)).all()
        assert capital == [D("2500")] and service.reconciled

        admin.inject_signal(
            db,
            strategy="trend",
            symbol="BTC/USDC",
            action=Action.BUY,
            timeframe=Timeframe.H4,
            clock=clock,
            price=D("90000"),
            stop_loss=D("88200"),
        )
        clock.advance(2)
        service.tick()

        with db.transaction() as s:
            position = s.scalars(select(Position)).one()
            stop = s.scalars(select(Order).where(Order.role == OrderRole.STOP_LOSS)).one()
            assert position.status is PositionStatus.OPEN and position.quantity > 0
            assert (stop.order_type, stop.status) == (OrderType.STOP_LOSS, OrderStatus.OPEN)
            assert stop.stop_price == D("88200")
            # The fee is paid in BTC, as on Binance without BNB: the stop sells what is left,
            # down to the lot step (0.00001); the remainder is dust.
            assert D(0) <= position.quantity - stop.quantity < D("0.00001")
            protected = stop.quantity
        assert stop.client_order_id in (tmp_path / "paper" / "state.json").read_text()
        held = service.engine.desk.adapter.fetch_balances()["BTC"]
        assert held.locked == protected  # the stop holds the coins on the (simulated) book

        prices["BTCUSDC"] = ("88000.00", "88010.00")  # the market falls through the stop
        clock.advance(service.cfg.order_poll_seconds)
        service.tick()

        with db.transaction() as s:
            position = s.scalars(select(Position)).one()
            stop = s.scalars(select(Order).where(Order.role == OrderRole.STOP_LOSS)).one()
            assert stop.status is OrderStatus.FILLED and stop.avg_fill_price == D("88000")
            assert position.status is PositionStatus.CLOSED
            assert position.close_reason is CloseReason.STOP_LOSS
            assert position.realized_pnl < 0
    finally:
        service.lock.release()
