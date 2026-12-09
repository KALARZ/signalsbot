"""A complete engine wired to the simulated exchange: validator, Risk Manager, execution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, select

from ksb.config.settings import Settings
from ksb.core.enums import (
    CapitalEventKind,
    Mode,
    NotificationStatus,
    OrderRole,
    OrderSide,
    OrderType,
    PositionSide,
    PositionStatus,
    Priority,
    TimeInForce,
)
from ksb.core.ids import client_order_id
from ksb.db.models import (
    CapitalEvent,
    EquitySnapshot,
    Notification,
    Order,
    Position,
    RiskDecision,
    SignalRecord,
)
from ksb.db.session import Database
from ksb.execution.engine import ExecutionEngine
from ksb.execution.health import ExchangeHealth, MonitoredAdapter, RulesBook
from ksb.execution.orders import OrderDesk
from ksb.risk.manager import MarketView, RiskManager
from ksb.runtime.commands import CommandExecutor
from ksb.runtime.pipeline import SignalPipeline
from ksb.sim.exchange import SimExchange
from ksb.validation.validator import SignalValidator
from tests.support import factories
from tests.support.clock import FakeClock

D = Decimal
MODE = Mode.PAPER


@dataclass
class World:
    clock: FakeClock
    db: Database
    settings: Settings
    exchange: SimExchange
    health: ExchangeHealth
    adapter: MonitoredAdapter
    rules: RulesBook
    desk: OrderDesk
    engine: ExecutionEngine
    validator: SignalValidator
    risk: RiskManager
    pipeline: SignalPipeline
    commands: CommandExecutor

    @classmethod
    def build(cls, sql_engine: Engine, **settings_overrides: Any) -> World:
        clock = FakeClock()
        db = Database(sql_engine)
        db.create_schema()
        settings = factories.settings(**settings_overrides)
        exchange = SimExchange(clock)
        exchange.add_symbol(factories.rules(factories.BTC), bid=D("89990"), ask=D("90000"))
        exchange.add_symbol(factories.rules(factories.ETH), bid=D("2999"), ask=D("3000"))
        exchange.set_balance("USDC", D("10000"))
        health = ExchangeHealth(
            clock,
            threshold=settings.execution.circuit_breaker_errors,
            cooldown=timedelta(minutes=settings.execution.circuit_breaker_minutes),
        )
        adapter = MonitoredAdapter(exchange, health)
        rules = RulesBook(adapter, settings.symbols, clock)
        rules.refresh_if_stale()
        desk = OrderDesk(
            db=db, adapter=adapter, rules=rules, mode=MODE, config=settings.execution, clock=clock
        )
        engine = ExecutionEngine(db=db, desk=desk, settings=settings, clock=clock)
        validator = SignalValidator(settings=settings, rules=rules, mode=MODE, clock=clock)
        risk = RiskManager(settings=settings, rules=rules, desk=desk, clock=clock)
        pipeline = SignalPipeline(
            db=db,
            settings=settings,
            validator=validator,
            risk=risk,
            engine=engine,
            adapter=adapter,
            clock=clock,
        )
        commands = CommandExecutor(
            db=db,
            engine=engine,
            settings=settings,
            clock=clock,
            check_mode=lambda _mode: None,  # tests replace it to refuse a mode
        )
        with db.transaction() as s:
            s.add(
                CapitalEvent(
                    mode=MODE,
                    ts=clock.now(),
                    kind=CapitalEventKind.DEPOSIT,
                    amount=D("10000"),
                    asset="USDC",
                    actor="test",
                )
            )
        return cls(
            clock,
            db,
            settings,
            exchange,
            health,
            adapter,
            rules,
            desk,
            engine,
            validator,
            risk,
            pipeline,
            commands,
        )

    # ------------------------------------------------------------------ setup helpers

    def store_signal(self, *, age: float = 0, **kwargs: Any) -> int:
        """What ingestion leaves behind: a ``received`` signal row. ``age`` in seconds."""
        ts = self.clock.now() - timedelta(seconds=age)
        record = SignalRecord.from_signal(factories.signal(ts=ts, **kwargs), MODE)
        record.received_at = self.clock.now()
        with self.db.transaction() as s:
            s.add(record)
            s.flush()
            return record.id

    def signal_record(self, record_id: int) -> SignalRecord:
        with self.db.transaction() as s:
            return s.get_one(SignalRecord, record_id)

    def market(self) -> MarketView:
        """Current quotes of every symbol and the free quote balance, as the pipeline reads them."""
        quotes = {symbol: self.exchange.fetch_quote(symbol) for symbol in self.exchange.quotes}
        return MarketView(quotes=quotes, free_quote=self.exchange.free["USDC"])

    def prepare_entry(
        self,
        *,
        quantity: str = "0.01",
        limit: str = "90450",
        stop: str = "88200",
        take_profit: str | None = "93600",
        trailing: str | None = None,
        symbol: str = factories.BTC,
        strategy: str = "trend",
    ) -> int:
        """What the Risk Manager leaves behind: decision, ``opening`` position, ``intent`` entry."""
        # The signal row only anchors the audit trail: the position carries the real values.
        sig = factories.signal(
            ts=self.clock.now(), symbol=symbol, strategy=strategy, price=limit, stop_loss=stop
        )
        with self.db.transaction() as s:
            record = SignalRecord.from_signal(sig, MODE)
            s.add(record)
            s.flush()
            decision = RiskDecision(
                mode=MODE,
                signal_id=record.id,
                approved=True,
                checks=[],
                inputs={},
                quantity=D(quantity),
                entry_price=D(limit),
                stop_loss=D(stop),
                take_profit=None if take_profit is None else D(take_profit),
                risk_amount=D("20"),
                config_hash="test",
            )
            s.add(decision)
            s.flush()
            position = Position(
                mode=MODE,
                venue=self.desk.venue,
                strategy=strategy,
                symbol=symbol,
                side=PositionSide.LONG,
                status=PositionStatus.OPENING,
                stop_loss=D(stop),
                initial_stop_loss=D(stop),
                take_profit=None if take_profit is None else D(take_profit),
                trailing_stop_pct=None if trailing is None else D(trailing),
                risk_amount=D("20"),
                open_signal_id=record.id,
                risk_decision_id=decision.id,
            )
            s.add(position)
            s.flush()
            self.desk.create(
                s,
                position,
                role=OrderRole.ENTRY,
                side=OrderSide.BUY,
                order_type=OrderType.LIMIT,
                quantity=D(quantity),
                client_order_id=client_order_id(MODE, OrderRole.ENTRY),
                price=D(limit),
                time_in_force=TimeInForce.IOC,
            )
            return position.id

    def open_position(self, **kwargs: Any) -> int:
        position_id = self.prepare_entry(**kwargs)
        self.engine.execute_entry(position_id)
        return position_id

    def add_snapshot(self, *, ago: timedelta, equity: str, high: str | None = None) -> None:
        """An earlier equity snapshot. The world's deposit is moved before it, or it would
        count as money coming in after the snapshot."""
        with self.db.transaction() as s:
            for event in s.query(CapitalEvent).all():
                event.ts = self.clock.now() - timedelta(days=30)
            s.add(
                EquitySnapshot(
                    mode=MODE,
                    ts=self.clock.now() - ago,
                    source="test",
                    equity=D(equity),
                    cash=D(equity),
                    positions_value=D(0),
                    unrealized_pnl=D(0),
                    realized_pnl_total=D(0),
                    high_water_mark=D(high or equity),
                    drawdown_pct=D(0),
                )
            )

    # ------------------------------------------------------------------ inspection

    def position(self, position_id: int) -> Position:
        with self.db.transaction() as s:
            return s.get_one(Position, position_id)

    def orders(self, position_id: int, role: OrderRole | None = None) -> list[Order]:
        with self.db.transaction() as s:
            query = select(Order).where(Order.position_id == position_id)
            if role is not None:
                query = query.where(Order.role == role)
            return list(s.scalars(query.order_by(Order.id)))

    def notifications(self, priority: Priority | None = None) -> list[str]:
        with self.db.transaction() as s:
            query = select(Notification).where(Notification.status == NotificationStatus.PENDING)
            if priority is not None:
                query = query.where(Notification.priority == priority)
            return [n.body for n in s.scalars(query.order_by(Notification.id))]

    def active_on_exchange(self, symbol: str = factories.BTC) -> list[str]:
        return sorted(o.client_order_id for o in self.exchange.open_orders_of(symbol))

    def tick(self, seconds: float = 15) -> None:
        """Let time pass and run one monitoring pass."""
        self.clock.advance(seconds)
        self.engine.poll()
