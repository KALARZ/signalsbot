"""Builds the processes from the settings file, the secrets and the mode in the database.

The exchange follows the mode stored in the database, never a flag: paper uses
the simulator on Binance's public prices (no keys), testnet the testnet keys,
live the real account's keys (read only from the unlocked secrets file). Before
the switch to live, and at every live start, the key's permissions are checked
(``key_permissions``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from sqlalchemy import inspect

from ksb.config.settings import Secrets, Settings
from ksb.core.enums import Mode
from ksb.core.timeutil import Clock
from ksb.db import migrate
from ksb.db.models import SystemState
from ksb.db.session import Database, system_state
from ksb.execution.adapters.base import BrokerAdapter, ExchangeError
from ksb.execution.adapters.binance import BinanceAdapter
from ksb.execution.adapters.paper import PaperAdapter, PaperGuardianVenue
from ksb.execution.engine import ExecutionEngine
from ksb.execution.health import ExchangeHealth, MonitoredAdapter, RulesBook
from ksb.execution.orders import OrderDesk
from ksb.execution.reconcile import Reconciler
from ksb.guardian.service import DirectAlerts, Guardian, GuardianVenue, TelegramDirect
from ksb.observability.logging import get_logger
from ksb.risk.manager import RiskManager
from ksb.runtime import key_permissions
from ksb.runtime.commands import CommandExecutor
from ksb.runtime.engine import EngineService
from ksb.runtime.errors import StartupRefused
from ksb.runtime.locks import lock_for
from ksb.runtime.modes import venue_name
from ksb.runtime.pipeline import SignalPipeline
from ksb.validation.validator import SignalValidator

if TYPE_CHECKING:
    from ksb.telegram_bot.bot import ControlBot

HUNDRED = Decimal(100)
NOT_INITIALIZED = "database non inizializzato: esegui 'ksb db upgrade'"

log = get_logger("factory")


def open_database(secrets: Secrets) -> Database:
    return Database.from_url(secrets.database_url.get_secret_value())


def read_mode(db: Database) -> Mode:
    """The mode in force, on a database at the latest migration.

    Raises ``DATABASE_DOWN`` errors while the database cannot be reached.
    """
    if not inspect(db.engine).has_table(SystemState.__tablename__):
        raise StartupRefused(NOT_INITIALIZED)
    issue = migrate.problem(db.engine)
    if issue is not None:
        raise StartupRefused(issue)
    with db.transaction() as s:
        try:
            return system_state(s).mode
        except RuntimeError:  # tables without the system_state row
            raise StartupRefused(NOT_INITIALIZED) from None


def market_data(settings: Settings, clock: Clock, *, testnet: bool = False) -> BinanceAdapter:
    """Binance's public rules and prices, without keys (of the testnet with ``testnet``)."""
    return BinanceAdapter.market_data(
        quote_asset=settings.quote_asset,
        clock=clock,
        timeout_seconds=settings.execution.request_timeout_seconds,
        testnet=testnet,
    )


def testnet_exchange(settings: Settings, secrets: Secrets, clock: Clock) -> BinanceAdapter:
    key, secret = secrets.binance_testnet_api_key, secrets.binance_testnet_api_secret
    if key is None or secret is None:
        raise StartupRefused(
            "modalità testnet: mancano KSB_BINANCE_TESTNET_API_KEY o KSB_BINANCE_TESTNET_API_SECRET"
        )
    return BinanceAdapter(
        api_key=key.get_secret_value(),
        api_secret=secret.get_secret_value(),
        testnet=True,
        quote_asset=settings.quote_asset,
        clock=clock,
        timeout_seconds=settings.execution.request_timeout_seconds,
        recv_window_ms=settings.execution.recv_window_ms,
    )


def live_exchange(settings: Settings, secrets: Secrets, clock: Clock) -> BinanceAdapter:
    """The real Binance account: money, not a test."""
    key, secret = secrets.binance_api_key, secrets.binance_api_secret
    if key is None or secret is None:
        raise StartupRefused(
            "modalità live: mancano KSB_BINANCE_API_KEY o KSB_BINANCE_API_SECRET "
            "(impostale con 'ksb secrets set', poi 'ksb unlock')"
        )
    return BinanceAdapter(
        api_key=key.get_secret_value(),
        api_secret=secret.get_secret_value(),
        testnet=False,
        quote_asset=settings.quote_asset,
        clock=clock,
        timeout_seconds=settings.execution.request_timeout_seconds,
        recv_window_ms=settings.execution.recv_window_ms,
    )


def account_exchange(
    mode: Mode, settings: Settings, secrets: Secrets, clock: Clock
) -> BinanceAdapter:
    """The Binance account of ``mode``: the testnet's or the real one (not in paper)."""
    if mode is Mode.LIVE:
        return live_exchange(settings, secrets, clock)
    if mode is Mode.TESTNET:
        return testnet_exchange(settings, secrets, clock)
    raise ValueError("paper trading has no Binance account")


def exchange_for(mode: Mode, settings: Settings, secrets: Secrets, clock: Clock) -> BrokerAdapter:
    """The exchange the engine trades on in ``mode``."""
    if mode is not Mode.PAPER:
        return account_exchange(mode, settings, secrets, clock)
    return PaperAdapter(
        market=market_data(settings, clock),
        clock=clock,
        state_path=Path(settings.paper.state_path),
        initial_balance=settings.paper.initial_balance,
        quote_asset=settings.quote_asset,
        fee_rate=settings.sizing.fee_rate_pct / HUNDRED,
    )


def mode_check(settings: Settings, secrets: Secrets, clock: Clock) -> Callable[[Mode], None]:
    """What is checked before changing the mode: the exchange of the new mode answers
    and lists every symbol of the basket; testnet and live accept their keys; for live,
    the key may only read and trade spot, from this server's IP address only.

    Raises ``StartupRefused``, or ``ExchangeError`` when the exchange cannot be asked.
    """

    def check(mode: Mode) -> None:
        exchange = (
            market_data(settings, clock)
            if mode is Mode.PAPER
            else account_exchange(mode, settings, secrets, clock)
        )
        rules = exchange.load_rules(settings.symbols)
        missing = [symbol for symbol in settings.symbols if symbol not in rules]
        if missing:
            raise StartupRefused("simboli non quotati: " + ", ".join(missing))
        if mode is not Mode.PAPER:
            exchange.fetch_balances()  # the keys are accepted
        if mode is Mode.LIVE:
            key_permissions.check(exchange)

    return check


def _health(settings: Settings, clock: Clock) -> ExchangeHealth:
    return ExchangeHealth(
        clock,
        threshold=settings.execution.circuit_breaker_errors,
        cooldown=timedelta(minutes=settings.execution.circuit_breaker_minutes),
    )


def build_engine(
    *, db: Database, settings: Settings, secrets: Secrets, mode: Mode, clock: Clock
) -> EngineService:
    # pandas and numpy: only the engine loads them. The guardian must start even if
    # the strategies' libraries are broken.
    from ksb.runtime.strategies import StrategyRunner

    cfg = settings.execution
    health = _health(settings, clock)
    exchange = exchange_for(mode, settings, secrets, clock)
    adapter = MonitoredAdapter(exchange, health)
    rules = RulesBook(adapter, settings.symbols, clock)
    desk = OrderDesk(db=db, adapter=adapter, rules=rules, mode=mode, config=cfg, clock=clock)
    engine = ExecutionEngine(db=db, desk=desk, settings=settings, clock=clock)
    commands = CommandExecutor(
        db=db,
        engine=engine,
        settings=settings,
        clock=clock,
        check_mode=mode_check(settings, secrets, clock),
    )
    pipeline = SignalPipeline(
        db=db,
        settings=settings,
        validator=SignalValidator(settings=settings, rules=rules, mode=mode, clock=clock),
        risk=RiskManager(settings=settings, rules=rules, desk=desk, clock=clock),
        engine=engine,
        adapter=adapter,
        clock=clock,
    )
    return EngineService(
        db=db,
        settings=settings,
        engine=engine,
        pipeline=pipeline,
        commands=commands,
        reconciler=Reconciler(engine),
        rules=rules,
        health=health,
        lock=lock_for(db.engine, "engine"),
        clock=clock,
        paper_capital=settings.paper.initial_balance if mode is Mode.PAPER else None,
        key_check=_key_check(exchange) if mode is Mode.LIVE else None,
        strategies=StrategyRunner(
            db=db,
            settings=settings,
            adapter=adapter,
            mode=mode,
            venue=engine.venue,
            clock=clock,
        ),
    )


def _key_check(exchange: BrokerAdapter) -> Callable[[], None]:
    if not isinstance(exchange, BinanceAdapter):  # pragma: no cover - live is Binance
        raise TypeError("live trades on Binance")
    return lambda: key_permissions.check(exchange)


def direct_alerts(settings: Settings, secrets: Secrets) -> TelegramDirect:
    alerts = TelegramDirect(secrets.telegram_bot_token, settings.telegram.allowed_user_ids)
    if secrets.telegram_bot_token is None or not settings.telegram.allowed_user_ids:
        log.warning(
            "direct_alerts_disabled",
            detail="KSB_TELEGRAM_BOT_TOKEN o telegram.allowed_user_ids mancanti",
        )
    return alerts


def build_guardian(
    *,
    db: Database,
    settings: Settings,
    secrets: Secrets,
    mode: Mode,
    clock: Clock,
    alerts: DirectAlerts,
) -> Guardian:
    venue: GuardianVenue
    if mode is Mode.PAPER:
        venue = PaperGuardianVenue(market_data(settings, clock))
    else:
        exchange = account_exchange(mode, settings, secrets, clock)
        venue = MonitoredAdapter(exchange, _health(settings, clock))
    return Guardian(
        db=db,
        settings=settings,
        mode=mode,
        venue_name=venue_name(mode),
        venue=venue,
        alerts=alerts,
        lock=lock_for(db.engine, "guardian"),
        clock=clock,
    )


class PublicPrices:
    """Best bids for the bot's /positions, from Binance's public prices: the testnet's in
    testnet, the real market's otherwise. No keys: the telegram process holds none."""

    def __init__(self, settings: Settings, clock: Clock) -> None:
        self.settings = settings
        self.clock = clock
        self._sources: dict[bool, BinanceAdapter] = {}

    def bids(self, mode: Mode, symbols: Sequence[str]) -> dict[str, Decimal]:
        testnet = mode is Mode.TESTNET
        source = self._sources.get(testnet)
        if source is None:
            source = market_data(self.settings, self.clock, testnet=testnet)
            self._sources[testnet] = source
        bids: dict[str, Decimal] = {}
        for symbol in symbols:
            try:
                bids[symbol] = source.fetch_quote(symbol).bid
            except ExchangeError as exc:
                log.warning("price_unavailable", symbol=symbol, error=str(exc))
        return bids


def build_telegram(
    *, db: Database, settings: Settings, secrets: Secrets, clock: Clock, config: Path
) -> ControlBot:
    """The bot; ``config`` is the settings file, read again by /backtest's process."""
    from telegram.ext import Application

    from ksb.telegram_bot.actions import Panel
    from ksb.telegram_bot.backtests import Backtests
    from ksb.telegram_bot.bot import ControlBot

    token = secrets.telegram_bot_token
    if token is None:
        raise StartupRefused("manca KSB_TELEGRAM_BOT_TOKEN: il bot Telegram non può partire")
    if not settings.telegram.allowed_user_ids:
        raise StartupRefused(
            "telegram.allowed_user_ids è vuoto: nessuno potrebbe usare il bot. "
            "Aggiungi il tuo user ID Telegram al file di configurazione"
        )
    return ControlBot(
        application=Application.builder().token(token.get_secret_value()).build(),
        panel=Panel(db=db, settings=settings, clock=clock),
        settings=settings,
        prices=PublicPrices(settings, clock),
        backtester=Backtests(config=str(config.resolve())),
        clock=clock,
        lock=lock_for(db.engine, "telegram"),
    )


def build_api(*, db: Database, settings: Settings, secrets: Secrets, clock: Clock) -> FastAPI:
    from ksb.api.app import create_app

    if not settings.api.enabled:
        raise StartupRefused("l'API dei webhook è spenta: per accenderla imposta api.enabled: true")
    return create_app(db=db, settings=settings, secrets=secrets, clock=clock)
