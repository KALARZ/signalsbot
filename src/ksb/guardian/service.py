"""The guardian: kill switch and watchdog, in a process of its own.

Every ``interval_seconds`` it:

1. values the bot's positions by itself (positions from the database, prices
   from the exchange) and checks the loss limits. A limit crossed blocks new
   entries in the database, cancels the bot's entry orders still open on the
   exchange and raises a critical alarm;
2. while entries are blocked (pause, kill switch, drawdown lock) cancels any
   entry order of the bot still open, so the block holds even if the engine is
   stuck;
3. alarms when the engine has been silent for two minutes;
4. when the database has not answered for two minutes, alarms directly on
   Telegram and cancels the entry orders on the exchange (fail-closed).

It never opens or closes a position, and never touches protective orders or
orders it did not create: on the exchange it can only read prices and open
orders, and cancel the bot's entry orders. It does not write orders in the
database either: the engine sees the cancellations at its next poll.

Alarms go straight to Telegram, in case the telegram process is down, and into
the outbox marked as sent, so they are not delivered twice.

It depends on the database, the exchange and Telegram only: nothing of the
engine is imported, so a fault there cannot stop it.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol

import httpx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.config.settings import RiskLimits, Settings
from ksb.core.enums import Mode, Priority
from ksb.core.ids import IdRole, parse_client_order_id
from ksb.core.timeutil import Clock, Every
from ksb.db.models import Position
from ksb.db.session import DATABASE_DOWN, Database, system_state
from ksb.execution.adapters.base import ExchangeError, OrderNotFound, OrderSnapshot, Quote
from ksb.observability import messages
from ksb.observability.audit import notify, record_event, throttled
from ksb.observability.heartbeat import beat, last_beat
from ksb.observability.logging import get_logger
from ksb.portfolio.equity import (
    HELD_STATUSES,
    MissingPrice,
    apply_breaches,
    check_losses,
    value_portfolio,
    write_snapshot,
)
from ksb.risk.limits import current_limits
from ksb.runtime.errors import LockLost, ModeChanged
from ksb.runtime.locks import ProcessLock

ACTOR = "guardian"
HUNDRED = Decimal(100)
LOCK_RETRY_SECONDS = 30.0

log = get_logger("guardian")


class GuardianVenue(Protocol):
    """All the guardian may do on the exchange."""

    def fetch_quote(self, symbol: str) -> Quote: ...

    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]: ...

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderSnapshot: ...


class DirectAlerts(Protocol):
    def send(self, text: str) -> bool:
        """Deliver ``text`` to the user now. False if it did not get through."""
        ...


class TelegramDirect:
    """Bot API ``sendMessage`` to every allowed user, without the telegram process."""

    URL = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(
        self,
        token: SecretStr | None,
        chat_ids: Sequence[int],
        *,
        client: httpx.Client | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.token = token
        self.chat_ids = list(chat_ids)
        self.client = client or httpx.Client()
        self.timeout = timeout

    def send(self, text: str) -> bool:
        if self.token is None or not self.chat_ids:
            return False
        url = self.URL.format(token=self.token.get_secret_value())
        delivered = True
        for chat_id in self.chat_ids:
            try:
                response = self.client.post(
                    url, json={"chat_id": chat_id, "text": text}, timeout=self.timeout
                )
                delivered = delivered and response.status_code == 200
            except httpx.HTTPError as exc:
                # Only the class: the message would contain the URL, and the URL the token.
                log.warning("telegram_direct_failed", error=type(exc).__name__)
                delivered = False
        return delivered


class Guardian:
    def __init__(
        self,
        *,
        db: Database,
        settings: Settings,
        mode: Mode,
        venue_name: str,
        venue: GuardianVenue,
        alerts: DirectAlerts,
        lock: ProcessLock,
        clock: Clock,
    ) -> None:
        self.db = db
        self.settings = settings
        self.cfg = settings.guardian
        self.mode = mode
        self.venue_name = venue_name
        self.venue = venue
        self.alerts = alerts
        self.lock = lock
        self.clock = clock
        self.fee_rate = settings.sizing.fee_rate_pct / HUNDRED
        self.stop_slippage = settings.sizing.stop_slippage_pct / HUNDRED
        self.started_at = clock.now()
        self._snapshot = Every(self.cfg.snapshot_seconds)
        self._engine_silent = False
        self._bot_silent = False
        self._db_down_since: datetime | None = None
        self._db_alerted = False
        self._blind_since: datetime | None = None
        self._blind_alerted = False
        self._stopping = threading.Event()

    # ================================================================== lifecycle

    def run(self) -> None:
        try:
            while not self.lock.acquire():
                log.warning("guardian_lock_busy")
                if self._stopping.wait(LOCK_RETRY_SECONDS):
                    return
            self.started_at = self.clock.now()
            log.info("guardian_started", mode=self.mode)
            while not self._stopping.is_set():
                try:
                    self.tick()
                except (LockLost, ModeChanged):
                    raise
                except Exception:
                    log.exception("guardian_tick_failed")  # try again at the next pass
                self._stopping.wait(self.cfg.interval_seconds)
        finally:
            self._shutdown()

    def stop(self) -> None:
        self._stopping.set()

    def _shutdown(self) -> None:
        """The last heartbeat says stopped, then the lock goes. Without the lock nothing is
        written: another guardian may hold it now, and the heartbeat is its own."""
        if not self.lock.held():
            return
        try:
            with self.db.transaction() as s:
                beat(s, ACTOR, status="stopped", started_at=self.started_at, now=self.clock.now())
        except Exception:
            log.warning("final_heartbeat_failed")
        self.lock.release()
        log.info("guardian_stopped")

    def tick(self) -> None:
        if not self.lock.held():
            raise LockLost("lock del guardian perso: un altro guardian potrebbe essere attivo")
        now = self.clock.now()
        try:
            with self.db.transaction() as s:
                state = system_state(s)
                mode = state.mode
                blocked = not state.entries_allowed(now)
                beat(s, ACTOR, status="running", started_at=self.started_at, now=now)
                engine_beat = last_beat(s, "engine")
                bot_beat = last_beat(s, "telegram")
                limits = current_limits(s, self.settings)
                symbols = self._held_symbols(s)
        except DATABASE_DOWN:
            self._database_down(now)
            return
        self._database_back(now)
        if mode is not self.mode:
            raise ModeChanged(f"modalità cambiata da {self.mode.value} a {mode.value}")
        self._watch_engine(now, engine_beat)
        if self.settings.telegram.allowed_user_ids:  # the bot is part of the system
            self._watch_bot(now, bot_beat)
        halted = False
        try:
            halted = self._check_losses(now, symbols, limits)
        except DATABASE_DOWN:
            self._database_down(now)
            return
        except Exception:
            # A fault here must not stop the rest: blocks are still enforced below.
            log.exception("loss_check_failed")
            self._alarm(
                Priority.CRITICAL,
                messages.guardian_error(self.mode),
                kind="watchdog",
                throttle_key="guardian_error",
            )
        if halted or blocked:
            self.cancel_entries()

    # ================================================================== checks

    def _check_losses(self, now: datetime, symbols: set[str], limits: RiskLimits) -> bool:
        """Value the positions and apply the loss limits. True if a block was applied now."""
        try:
            quotes = {symbol: self.venue.fetch_quote(symbol) for symbol in sorted(symbols)}
        except ExchangeError as exc:
            self._blind(now, type(exc).__name__)
            return False
        try:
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
                    venue=self.venue_name,
                )
                check = check_losses(s, self.mode, now, valuation, limits)
                halts = apply_breaches(s, now, check, actor=ACTOR)
                # A block is always recorded with the equity that caused it: when it ends,
                # the window starts from that equity, not from one before the loss, which
                # would block again at once for a whole new period.
                if halts or self._snapshot.due(now):
                    write_snapshot(s, self.mode, now, valuation, check, source=ACTOR)
                    self._snapshot.done(now)
                for halt in halts:
                    record_event(
                        s,
                        actor=ACTOR,
                        event_type="kill_switch",
                        mode=self.mode,
                        data={"kind": halt.kind, "loss_pct": halt.loss_pct, "until": halt.until},
                        ts=now,
                    )
        except MissingPrice as exc:  # a position opened meanwhile: next pass
            self._blind(now, f"prezzo mancante per {exc}")
            return False
        self._seeing()
        for halt in halts:
            log.warning("kill_switch", kind=halt.kind, loss_pct=str(halt.loss_pct))
            self._alarm(
                Priority.CRITICAL,
                messages.kill_switch(
                    self.mode, messages.HALT_KINDS[halt.kind], halt.loss_pct, halt.until
                ),
                kind="kill_switch",
            )
        return bool(halts)

    def cancel_entries(self) -> list[str]:
        """Cancel the bot's entry orders of this mode still open on the exchange."""
        try:
            orders = self.venue.fetch_open_orders()
        except ExchangeError as exc:
            log.warning("open_orders_unreadable", error=type(exc).__name__)
            return []
        cancelled: list[str] = []
        for order in orders:
            parsed = parse_client_order_id(order.client_order_id)
            if parsed is None or parsed.mode is not self.mode or parsed.role is not IdRole.ENTRY:
                continue  # the user's orders and the protective ones are never touched
            try:
                self.venue.cancel_order(order.symbol, order.client_order_id)
            except OrderNotFound:
                continue  # filled or cancelled meanwhile
            except ExchangeError as exc:
                log.warning("entry_cancel_failed", order=order.client_order_id, error=str(exc))
                continue
            cancelled.append(order.client_order_id)
        if cancelled:
            log.warning("entries_cancelled", orders=cancelled)
            try:
                with self.db.transaction() as s:
                    record_event(
                        s,
                        actor=ACTOR,
                        event_type="entries_cancelled",
                        mode=self.mode,
                        data={"orders": cancelled},
                        ts=self.clock.now(),
                    )
            except DATABASE_DOWN:
                pass  # the cancellations stand; the log keeps the record
        return cancelled

    def _watch_engine(self, now: datetime, last: datetime | None) -> None:
        reference = last or self.started_at  # never seen: the timeout counts from our start
        silent_for = int((now - reference).total_seconds())
        if silent_for >= self.cfg.engine_heartbeat_timeout_seconds:
            if not self._engine_silent:
                self._engine_silent = True
                self._alarm(
                    Priority.WARNING, messages.engine_silent(self.mode, silent_for), kind="watchdog"
                )
        elif self._engine_silent:
            self._engine_silent = False
            self._alarm(Priority.INFO, messages.engine_back(self.mode), kind="watchdog")

    def _watch_bot(self, now: datetime, last: datetime | None) -> None:
        """The Telegram bot is silent: commands and notifications are not getting through."""
        reference = last or self.started_at
        silent_for = int((now - reference).total_seconds())
        if silent_for >= self.cfg.telegram_heartbeat_timeout_seconds:
            if not self._bot_silent:
                self._bot_silent = True
                self._alarm(
                    Priority.WARNING, messages.bot_silent(self.mode, silent_for), kind="watchdog"
                )
        elif self._bot_silent:
            self._bot_silent = False
            self._alarm(Priority.INFO, messages.bot_back(self.mode), kind="watchdog")

    def _database_down(self, now: datetime) -> None:
        if self._db_down_since is None:
            self._db_down_since = now
            log.warning("database_unavailable")
        down_for = int((now - self._db_down_since).total_seconds())
        if down_for < self.cfg.db_timeout_seconds:
            return
        self.cancel_entries()  # at every pass while it lasts: nothing can be checked
        if not self._db_alerted:
            self._db_alerted = True
            if not self.alerts.send(messages.database_down(self.mode, down_for)):
                log.error("database_down_alarm_not_delivered")

    def _database_back(self, now: datetime) -> None:
        if self._db_down_since is None:
            return
        down_for = int((now - self._db_down_since).total_seconds())
        log.info("database_back", seconds=down_for)
        if self._db_alerted:
            self._alarm(Priority.INFO, messages.database_back(self.mode, down_for), kind="watchdog")
        self._db_down_since = None
        self._db_alerted = False

    def _blind(self, now: datetime, detail: str) -> None:
        """Positions cannot be valued: the loss limits are not being checked by us."""
        log.warning("valuation_failed", detail=detail)
        if self._blind_since is None:
            self._blind_since = now
        blind_for = int((now - self._blind_since).total_seconds())
        if blind_for >= self.cfg.db_timeout_seconds and not self._blind_alerted:
            self._blind_alerted = True
            self._alarm(
                Priority.WARNING, messages.guardian_blind(self.mode, blind_for), kind="watchdog"
            )

    def _seeing(self) -> None:
        self._blind_since = None
        self._blind_alerted = False

    # ================================================================== helpers

    def _held_symbols(self, s: Session) -> set[str]:
        rows = s.execute(
            select(Position.symbol, Position.quantity)
            .where(Position.mode == self.mode, Position.venue == self.venue_name)
            .where(Position.status.in_(HELD_STATUSES))
        ).all()
        return {symbol for symbol, quantity in rows if quantity > 0}

    def _alarm(
        self, priority: Priority, body: str, *, kind: str, throttle_key: str | None = None
    ) -> None:
        """Straight to Telegram, then into the outbox: as sent, or pending if not delivered."""
        now = self.clock.now()
        if throttle_key is not None:
            try:
                with self.db.transaction() as s:
                    if throttled(s, throttle_key, now):
                        return
            except DATABASE_DOWN:
                pass
        delivered = self.alerts.send(body)
        try:
            with self.db.transaction() as s:
                notify(
                    s,
                    priority=priority,
                    kind=kind,
                    body=body,
                    now=now,
                    throttle_key=throttle_key,
                    sent_at=now if delivered else None,
                )
        except DATABASE_DOWN:
            log.warning("alarm_not_recorded", delivered=delivered)
