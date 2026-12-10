"""The engine process: signals, orders, protection, reconciliation and equity.

``start`` runs once the lock is held: in live the API key's permissions are
checked (refused if it can do more than read and trade spot, or from any IP;
if Binance does not answer, a warning and the start goes on: the switch to live
checked it), every configured symbol must be listed by the exchange, a first
paper run records the simulated account as the bot's capital, then a startup
reconciliation runs.

``tick`` runs every ``signal_poll_seconds``:

1. the lock is still held and the mode unchanged, otherwise the process stops;
2. trading rules reloaded when stale;
3. reconciliation every ``reconcile_seconds``, sooner after a failure or when
   an order has an unknown outcome;
4. commands from Telegram (runtime/commands.py): before the signals, so a
   /closeall is not overtaken by an entry. After a /mode the process stops here
   and is built again for the new mode;
5. pending signals: validator, Risk Manager, orders;
6. order states and positions every ``order_poll_seconds``;
7. equity snapshot and loss limits every ``snapshot_seconds``;
8. alerts of the circuit breaker, heartbeat.

Each step runs on its own: a failing step is logged and alerted, and the others
go on. When a step that touches orders fails, no new entry is opened until a
reconciliation completes, as after a crash and a restart. Protection and exits
never wait for it.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select

from ksb.config.settings import Settings
from ksb.core.enums import CapitalEventKind, Mode, Priority
from ksb.core.timeutil import Clock, Every
from ksb.db.models import CapitalEvent, Order, Position
from ksb.db.session import DATABASE_DOWN, Database, system_state
from ksb.execution.adapters.base import ExchangeError
from ksb.execution.engine import ExecutionEngine
from ksb.execution.health import ExchangeHealth, RulesBook
from ksb.execution.orders import UNRESOLVED
from ksb.execution.reconcile import Reconciler, ReconcileReport
from ksb.observability import messages
from ksb.observability.audit import notify, record_event
from ksb.observability.heartbeat import beat
from ksb.observability.logging import get_logger
from ksb.portfolio.equity import (
    HELD_STATUSES,
    apply_breaches,
    check_losses,
    value_portfolio,
    write_snapshot,
)
from ksb.risk.limits import current_limits
from ksb.risk.manager import Gate
from ksb.runtime.commands import CommandExecutor
from ksb.runtime.errors import LockLost, ModeChanged, StartupRefused
from ksb.runtime.locks import ProcessLock
from ksb.runtime.pipeline import SignalPipeline

if TYPE_CHECKING:  # pandas and numpy: loaded by the engine only (factory.build_engine)
    from ksb.runtime.strategies import StrategyRunner

ACTOR = "engine"
HUNDRED = Decimal(100)
ORDER_STEPS = frozenset({"signals", "orders", "commands"})  # the books may be behind
RULES_REFRESH_SECONDS = 60.0
INCOMPLETE_ALERT_AFTER = timedelta(minutes=5)
RETRY_SECONDS = 30.0


class EngineService:
    def __init__(
        self,
        *,
        db: Database,
        settings: Settings,
        engine: ExecutionEngine,
        pipeline: SignalPipeline,
        commands: CommandExecutor,
        reconciler: Reconciler,
        rules: RulesBook,
        health: ExchangeHealth,
        lock: ProcessLock,
        clock: Clock,
        paper_capital: Decimal | None = None,
        strategies: StrategyRunner | None = None,
        key_check: Callable[[], None] | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.cfg = settings.execution
        self.engine = engine
        self.pipeline = pipeline
        self.commands = commands
        self.reconciler = reconciler
        self.rules = rules
        self.health = health
        self.adapter = engine.adapter
        self.lock = lock
        self.clock = clock
        self.mode = engine.mode
        self.venue = engine.venue
        self.paper_capital = paper_capital
        self.strategies = strategies
        self.key_check = key_check
        self.fee_rate = settings.sizing.fee_rate_pct / HUNDRED
        self.stop_slippage = settings.sizing.stop_slippage_pct / HUNDRED
        self.log = get_logger("engine")
        self.started_at: datetime | None = None
        self.reconciled = False
        self.blocked_symbols: frozenset[str] = frozenset()
        self.last_report: ReconcileReport | None = None
        self._report_at: datetime | None = None
        self._reconcile_now = False
        self._incomplete_since: datetime | None = None
        self._incomplete_alerted = False
        self._database_down = False
        self._heartbeat = Every(self.cfg.heartbeat_seconds)
        self._rules_refresh = Every(RULES_REFRESH_SECONDS)
        self._reconcile = Every(self.cfg.reconcile_seconds)
        self._poll = Every(self.cfg.order_poll_seconds)
        self._snapshot = Every(self.cfg.snapshot_seconds)
        self._stopping = threading.Event()

    # ================================================================== lifecycle

    def run(self) -> None:
        """Wait for the lock, start, then tick until ``stop``.

        StartupRefused, LockLost and ModeChanged end the process.
        """
        try:
            if not self._wait_for_lock() or not self._start_with_retries():
                return
            while not self._stopping.is_set():
                self.tick()
                self._stopping.wait(self.cfg.signal_poll_seconds)
        finally:
            self._shutdown()

    def stop(self) -> None:
        self._stopping.set()

    def start(self) -> None:
        """Startup checks and reconciliation. Call with the lock held."""
        with self.db.transaction() as s:
            current = system_state(s).mode
        if current is not self.mode:
            raise StartupRefused(
                f"nel database la modalità è {current.value}, l'engine era pronto per "
                f"{self.mode.value}"
            )
        if self.key_check is not None:
            self._check_key(self.key_check)
        self.rules.refresh_if_stale(self.settings.symbols)
        self._rules_refresh.done(self.clock.now())
        missing = self.rules.missing(self.settings.symbols)
        if missing:
            raise StartupRefused("simboli non quotati sull'exchange: " + ", ".join(missing))
        if self.strategies is not None:
            self.strategies.check()
        if self.paper_capital is not None:
            self._fund_paper(self.paper_capital)
        interrupted = self.commands.recover()
        if interrupted:
            self.log.warning("commands_interrupted", count=interrupted)
        self.started_at = self.clock.now()
        self._beat("reconciling")
        self._run_reconcile(startup=True)
        self._beat()
        self.log.info("engine_started", mode=self.mode, reconciled=self.reconciled)

    def tick(self) -> None:
        if self.started_at is None:
            raise RuntimeError("tick before start")
        if not self.lock.held():
            raise LockLost("lock dell'engine perso: un altro engine potrebbe essere attivo")
        try:
            with self.db.transaction() as s:
                mode = system_state(s).mode
        except DATABASE_DOWN:
            self._on_database_down()
            return
        if self._database_down:
            self._database_down = False
            self.log.info("database_back")
        if mode is not self.mode:
            raise ModeChanged(f"modalità cambiata da {self.mode.value} a {mode.value}")

        now = self.clock.now()
        if self._rules_refresh.due(now):
            self._rules_refresh.done(now)
            self._step("rules", lambda: self.rules.refresh_if_stale(self.settings.symbols))
        self._step("reconcile", lambda: self._reconcile_if_due(now))
        self._step("commands", self.commands.run)
        if self.commands.switched_to is not None:
            raise ModeChanged(
                f"modalità cambiata da Telegram: {self.mode.value} → "
                f"{self.commands.switched_to.value}"
            )
        if self.strategies is not None:
            self._step("strategies", self.strategies.run)
        self._step("signals", self._signals)
        if self.pipeline.reconcile_needed or self.commands.reconcile_needed:
            self.pipeline.reconcile_needed = False
            self.commands.reconcile_needed = False
            self._step("reconcile", self._run_reconcile)
        if self._poll.due(now):
            self._poll.done(now)
            self._step("orders", self.engine.poll)
        if self._snapshot.due(now):
            self._snapshot.done(now)
            self._step("equity", self._take_snapshot)
        self._step("alerts", self._alerts)
        if self._heartbeat.due(now):
            self._step("heartbeat", self._beat)

    def _wait_for_lock(self) -> bool:
        while not self.lock.acquire():
            self.log.warning("engine_lock_busy")
            if self._stopping.wait(RETRY_SECONDS):
                return False
        return True

    def _start_with_retries(self) -> bool:
        """Retry while the exchange or the database is unreachable; give up on a refusal."""
        while not self._stopping.is_set():
            try:
                self.start()
                return True
            except StartupRefused as exc:
                self.log.error("startup_refused", reason=str(exc))
                self._notify_refused(str(exc))
                raise
            except (ExchangeError, *DATABASE_DOWN) as exc:
                self.log.warning("startup_failed", error=type(exc).__name__)
                self._stopping.wait(RETRY_SECONDS)
        return False

    def _shutdown(self) -> None:
        if not self.lock.held():
            return
        try:
            self._beat("stopped")
        except Exception:
            self.log.warning("final_heartbeat_failed")
        self.lock.release()
        self.log.info("engine_stopped")

    # ================================================================== steps

    def _step(self, name: str, action: Callable[[], object]) -> bool:
        try:
            action()
            return True
        except DATABASE_DOWN:
            self._on_database_down()
        except ExchangeError as exc:
            # The circuit breaker counts these and alerts; the books may be behind.
            self.log.warning("step_exchange_error", step=name, error=str(exc))
            self._hold_entries(name)
        except Exception:
            self.log.exception("step_failed", step=name)
            held = self._hold_entries(name)
            self._notify(
                Priority.CRITICAL,
                messages.engine_error(self.mode, name, entries_held=held),
                throttle_key=f"engine_error:{name}",
            )
        return False

    def _hold_entries(self, step: str) -> bool:
        """After a failure in ``step``: no new entries until a reconciliation completes."""
        if step == "reconcile":
            self.reconciled = False  # retried on schedule, not at every tick
            return True
        if step in ORDER_STEPS:
            self.reconciled = False
            self._reconcile_now = True
            return True
        return False

    def _on_database_down(self) -> None:
        # Nothing can be saved, so nothing is sent. When it is back, reconcile first:
        # an order may have gone out just before the database stopped answering.
        if not self._database_down:
            self._database_down = True
            self.log.warning("database_unavailable")
        self.reconciled = False
        self._reconcile_now = True

    def _reconcile_if_due(self, now: datetime) -> None:
        due = self._reconcile_now or self._reconcile.due(now)
        if not due:
            # An order of unknown outcome: look again soon, not only every minute.
            since = self._reconcile.since(now)
            waited = since is not None and since >= self.cfg.order_poll_seconds
            due = waited and self._has_unresolved_orders()
        if due:
            self._run_reconcile()

    def _run_reconcile(self, *, startup: bool = False) -> None:
        now = self.clock.now()
        self._reconcile_now = False
        self._reconcile.done(now)
        report = self.reconciler.run(startup=startup)
        self.last_report = report
        self._report_at = now
        self.reconciled = report.complete
        self.blocked_symbols = frozenset(report.blocked_symbols)
        if report.complete:
            self._incomplete_since = None
            self._incomplete_alerted = False
        elif self._incomplete_since is None:
            self._incomplete_since = now

    def _signals(self) -> None:
        with self.db.transaction() as s:
            limits = current_limits(s, self.settings)
        self.pipeline.run(self._gate, limits)

    def _gate(self) -> Gate:
        return Gate(
            reconciled=self.reconciled,
            exchange_ok=not self.health.is_open(),
            blocked_symbols=self.blocked_symbols,
        )

    def _take_snapshot(self) -> None:
        """Equity of the bot, loss limits, and the kill switch if one is crossed."""
        with self.db.transaction() as s:
            limits = current_limits(s, self.settings)
        symbols = self._held_symbols()
        quotes = {symbol: self.adapter.fetch_quote(symbol) for symbol in sorted(symbols)}
        now = self.clock.now()
        with self.db.transaction() as s:
            # The state row first: a /resume committed meanwhile is seen with its reset
            # snapshot, instead of being undone by a check made on the data before it.
            system_state(s, for_update=True)
            valuation = value_portfolio(
                s,
                self.mode,
                quotes,
                fee_rate=self.fee_rate,
                stop_slippage=self.stop_slippage,
                venue=self.venue,
            )
            check = check_losses(s, self.mode, now, valuation, limits)
            write_snapshot(s, self.mode, now, valuation, check, source=ACTOR)
            for halt in apply_breaches(s, now, check, actor=ACTOR):
                self.log.warning("kill_switch", kind=halt.kind, loss_pct=str(halt.loss_pct))
                record_event(
                    s,
                    actor=ACTOR,
                    event_type="kill_switch",
                    mode=self.mode,
                    data={"kind": halt.kind, "loss_pct": halt.loss_pct, "until": halt.until},
                    ts=now,
                )
                notify(
                    s,
                    priority=Priority.CRITICAL,
                    kind="kill_switch",
                    body=messages.kill_switch(
                        self.mode, messages.HALT_KINDS[halt.kind], halt.loss_pct, halt.until
                    ),
                    now=now,
                )

    def _alerts(self) -> None:
        now = self.clock.now()
        alert = self.health.pending_alert
        if alert is not None:
            if alert == "banned":
                minutes = max(1, math.ceil(self.health.pause_remaining() / 60))
                priority, body = Priority.CRITICAL, messages.exchange_banned(self.mode, minutes)
            else:
                minutes = int(self.health.cooldown.total_seconds() // 60)
                body = messages.circuit_breaker(self.mode, self.health.threshold, minutes)
                priority = Priority.WARNING
            with self.db.transaction() as s:
                notify(s, priority=priority, kind="exchange", body=body, now=now)
            self.health.take_alert()
        since = self._incomplete_since
        late = since is not None and now - since >= INCOMPLETE_ALERT_AFTER
        if since is not None and late and not self._incomplete_alerted:
            problems = [] if self.last_report is None else self.last_report.problems
            minutes = int((now - since).total_seconds() // 60)
            self._notify(
                Priority.WARNING, messages.reconcile_incomplete(self.mode, minutes, problems)
            )
            self._incomplete_alerted = True

    def _beat(self, status: str | None = None) -> None:
        now = self.clock.now()
        if status is None:
            healthy = self.reconciled and not self.health.is_open()
            status = "running" if healthy else "degraded"
        with self.db.transaction() as s:
            beat(
                s,
                ACTOR,
                status=status,
                started_at=self.started_at or now,
                now=now,
                details={
                    "mode": self.mode,
                    "reconciled": self.reconciled,
                    "exchange_ok": not self.health.is_open(),
                    "blocked_symbols": sorted(self.blocked_symbols),
                    **self._balances(),
                },
            )
        self._heartbeat.done(now)

    def _balances(self) -> dict[str, object]:
        """The account's balances of the quote asset and of the basket, as the last
        reconciliation read them: /balance shows them without holding exchange keys."""
        report = self.last_report
        if report is None or not report.balances:
            return {}
        assets = {self.settings.quote_asset, *(s.split("/")[0] for s in self.settings.symbols)}
        return {
            "balances": {
                asset: {"free": balance.free, "locked": balance.locked}
                for asset, balance in sorted(report.balances.items())
                if asset in assets
            },
            "balances_at": self._report_at,
        }

    # ================================================================== helpers

    def _fund_paper(self, amount: Decimal) -> None:
        """First paper run: the simulated account's balance becomes the bot's capital."""
        now = self.clock.now()
        with self.db.transaction() as s:
            funded = s.scalars(
                select(CapitalEvent.id).where(CapitalEvent.mode == Mode.PAPER).limit(1)
            ).first()
            if funded is not None:
                return
            s.add(
                CapitalEvent(
                    mode=Mode.PAPER,
                    ts=now,
                    kind=CapitalEventKind.DEPOSIT,
                    amount=amount,
                    asset=self.settings.quote_asset,
                    actor=ACTOR,
                    note="capitale iniziale del conto simulato",
                )
            )
            record_event(
                s,
                actor=ACTOR,
                event_type="paper_funded",
                mode=Mode.PAPER,
                data={"amount": amount},
                ts=now,
            )

    def _held_symbols(self) -> set[str]:
        with self.db.transaction() as s:
            rows = s.execute(
                select(Position.symbol, Position.quantity)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status.in_(HELD_STATUSES))
            ).all()
        return {symbol for symbol, quantity in rows if quantity > 0}

    def _has_unresolved_orders(self) -> bool:
        with self.db.transaction() as s:
            found = s.scalars(
                select(Order.id)
                .where(Order.mode == self.mode, Order.venue == self.venue)
                .where(Order.status.in_(UNRESOLVED))
                .limit(1)
            ).first()
        return found is not None

    def _notify(self, priority: Priority, body: str, *, throttle_key: str | None = None) -> None:
        try:
            with self.db.transaction() as s:
                notify(
                    s,
                    priority=priority,
                    kind="engine",
                    body=body,
                    now=self.clock.now(),
                    throttle_key=throttle_key,
                )
        except Exception:
            self.log.warning("notification_not_saved", body=body)

    def _check_key(self, key_check: Callable[[], None]) -> None:
        """A key with too many permissions stops the start (StartupRefused); if Binance
        cannot be asked, the start goes on with a warning."""
        try:
            key_check()
        except ExchangeError as exc:
            self.log.warning("key_permissions_unverified", error=str(exc))
            self._notify(
                Priority.WARNING,
                messages.key_unverified(self.mode, str(exc)),
                throttle_key="key_unverified",
            )
        else:
            self.log.info("key_permissions_ok")

    def _notify_refused(self, reason: str) -> None:
        self._notify(
            Priority.CRITICAL,
            messages.startup_refused(self.mode, reason),
            throttle_key="startup_refused",
        )
