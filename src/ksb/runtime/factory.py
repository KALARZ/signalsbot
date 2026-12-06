"""Builds the processes from the settings file, the secrets and the mode in the database.

The exchange follows the mode stored in the database, never a flag: paper uses
the simulator on Binance's public prices (no keys), testnet uses the testnet
keys only, and live is refused until the pre-live checks exist (Phase 5). The
real-account keys are never read here.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy import inspect

from ksb.config.settings import Secrets, Settings
from ksb.core.enums import Mode
from ksb.core.timeutil import Clock
from ksb.db.models import SystemState
from ksb.db.session import Database, system_state
from ksb.execution.adapters import binance, paper
from ksb.execution.adapters.base import BrokerAdapter
from ksb.execution.adapters.binance import BinanceAdapter
from ksb.execution.adapters.paper import PaperAdapter, PaperGuardianVenue
from ksb.execution.engine import ExecutionEngine
from ksb.execution.health import ExchangeHealth, MonitoredAdapter, RulesBook
from ksb.execution.orders import OrderDesk
from ksb.execution.reconcile import Reconciler
from ksb.guardian.service import DirectAlerts, Guardian, GuardianVenue, TelegramDirect
from ksb.observability.logging import get_logger
from ksb.risk.manager import RiskManager
from ksb.runtime.engine import EngineService
from ksb.runtime.errors import StartupRefused
from ksb.runtime.locks import lock_for
from ksb.runtime.pipeline import SignalPipeline
from ksb.validation.validator import SignalValidator

HUNDRED = Decimal(100)
LIVE_REFUSED = "la modalità live si abilita solo dopo i controlli pre-live (Fase 5)"
NOT_INITIALIZED = "database non inizializzato: esegui 'ksb db init'"

log = get_logger("factory")


def open_database(secrets: Secrets) -> Database:
    return Database.from_url(secrets.database_url.get_secret_value())


def read_mode(db: Database) -> Mode:
    """The mode in force. Raises ``DATABASE_DOWN`` errors while the database cannot be reached."""
    if not inspect(db.engine).has_table(SystemState.__tablename__):
        raise StartupRefused(NOT_INITIALIZED)
    with db.transaction() as s:
        try:
            return system_state(s).mode
        except RuntimeError:  # tables without the system_state row
            raise StartupRefused(NOT_INITIALIZED) from None


def venue_name(mode: Mode) -> str:
    """The venue of the bot's positions and orders in ``mode``: engine and guardian agree."""
    return paper.VENUE if mode is Mode.PAPER else binance.VENUE


def market_data(settings: Settings, clock: Clock) -> BinanceAdapter:
    """Binance's public rules and prices, without keys."""
    return BinanceAdapter.market_data(
        quote_asset=settings.quote_asset,
        clock=clock,
        timeout_seconds=settings.execution.request_timeout_seconds,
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


def exchange_for(mode: Mode, settings: Settings, secrets: Secrets, clock: Clock) -> BrokerAdapter:
    """The exchange the engine trades on in ``mode``."""
    if mode is Mode.LIVE:
        raise StartupRefused(LIVE_REFUSED)
    if mode is Mode.TESTNET:
        return testnet_exchange(settings, secrets, clock)
    return PaperAdapter(
        market=market_data(settings, clock),
        clock=clock,
        state_path=Path(settings.paper.state_path),
        initial_balance=settings.paper.initial_balance,
        quote_asset=settings.quote_asset,
        fee_rate=settings.sizing.fee_rate_pct / HUNDRED,
    )


def _health(settings: Settings, clock: Clock) -> ExchangeHealth:
    return ExchangeHealth(
        clock,
        threshold=settings.execution.circuit_breaker_errors,
        cooldown=timedelta(minutes=settings.execution.circuit_breaker_minutes),
    )


def build_engine(
    *, db: Database, settings: Settings, secrets: Secrets, mode: Mode, clock: Clock
) -> EngineService:
    cfg = settings.execution
    health = _health(settings, clock)
    adapter = MonitoredAdapter(exchange_for(mode, settings, secrets, clock), health)
    rules = RulesBook(adapter, settings.symbols, clock)
    desk = OrderDesk(db=db, adapter=adapter, rules=rules, mode=mode, config=cfg, clock=clock)
    engine = ExecutionEngine(db=db, desk=desk, settings=settings, clock=clock)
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
        reconciler=Reconciler(engine),
        rules=rules,
        health=health,
        lock=lock_for(db.engine, "engine"),
        clock=clock,
        paper_capital=settings.paper.initial_balance if mode is Mode.PAPER else None,
    )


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
    if mode is Mode.LIVE:
        raise StartupRefused(LIVE_REFUSED)
    if mode is Mode.TESTNET:
        exchange = testnet_exchange(settings, secrets, clock)
        venue = MonitoredAdapter(exchange, _health(settings, clock))
    else:
        venue = PaperGuardianVenue(market_data(settings, clock))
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


def build_api(*, db: Database, settings: Settings, secrets: Secrets, clock: Clock) -> FastAPI:
    from ksb.api.app import create_app

    if not settings.api.enabled:
        raise StartupRefused("l'API dei webhook è spenta: per accenderla imposta api.enabled: true")
    return create_app(db=db, settings=settings, secrets=secrets, clock=clock)
