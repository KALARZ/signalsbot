"""From a stored signal to an order: Validator, Risk Manager, Execution Engine.

Signals are taken one at a time, oldest first. Prices and the free balance are
read before the decision; the decision, the position and the entry intent are
committed together; only then does the engine send the order.

A signal that cannot be decided yet (no price or no answer from the exchange)
stays ``received`` and is looked at again at the next pass, where freshness
decides whether it is still worth acting on.

A fault in one signal's path (a bug, a symbol the exchange does not list) marks
that signal ``error``, alerts, and lets the signals behind it through. Only a
database that cannot be reached stops the pass: nothing could be recorded.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ksb.config.settings import RiskLimits, Settings
from ksb.core.enums import Action, CloseReason, PositionStatus, Priority, SignalStatus
from ksb.core.timeutil import Clock
from ksb.db.models import Position, SignalRecord
from ksb.db.session import DATABASE_DOWN, Database
from ksb.execution.adapters.base import BrokerAdapter, ExchangeError
from ksb.execution.engine import ExecutionEngine
from ksb.observability import messages
from ksb.observability.audit import notify
from ksb.observability.logging import get_logger
from ksb.portfolio.equity import HELD_STATUSES
from ksb.risk.manager import Decision, DecisionKind, Gate, MarketView, RiskManager
from ksb.validation.validator import SignalValidator

BATCH = 20
SLOT_TAKEN = "c'è già una posizione della strategia"


class SignalPipeline:
    def __init__(
        self,
        *,
        db: Database,
        settings: Settings,
        validator: SignalValidator,
        risk: RiskManager,
        engine: ExecutionEngine,
        adapter: BrokerAdapter,
        clock: Clock,
    ) -> None:
        self.db = db
        self.settings = settings
        self.validator = validator
        self.risk = risk
        self.engine = engine
        self.adapter = adapter
        self.mode = engine.mode
        self.venue = engine.venue
        self.clock = clock
        self.log = get_logger("signals")
        # Set when the engine failed half-way through a signal: the caller reconciles
        # at once instead of waiting for the next periodic run, then clears it.
        self.reconcile_needed = False

    def run(self, gate: Gate | Callable[[], Gate], limits: RiskLimits) -> int:
        """Process the pending signals. Returns how many were decided.

        A callable ``gate`` is asked again before each signal, so a breaker that
        opens half-way through the batch holds back the signals after it. After a
        failure that leaves an order unsure the batch stops: the rest waits for
        the reconciliation.
        """
        with self.db.transaction() as s:
            ids = list(
                s.scalars(
                    select(SignalRecord.id)
                    .where(SignalRecord.mode == self.mode)
                    .where(SignalRecord.status == SignalStatus.RECEIVED)
                    .order_by(SignalRecord.id)
                    .limit(BATCH)
                )
            )
        decided = 0
        for signal_id in ids:
            if self.reconcile_needed:
                break
            current = gate() if callable(gate) else gate
            try:
                decided += self.process(signal_id, current, limits)
            except DATABASE_DOWN:
                raise
            except Exception:
                self.log.exception("signal_failed", signal=signal_id)
                self._fail(signal_id)
                decided += 1
        return decided

    def process(self, signal_id: int, gate: Gate, limits: RiskLimits) -> bool:
        """Decide one signal and act on it. False if it is left for the next pass."""
        with self.db.transaction() as s:
            record = s.get_one(SignalRecord, signal_id)
            if record.status is not SignalStatus.RECEIVED:
                return False
            needs_prices = record.action is Action.BUY
            symbols = {record.symbol, *self._held_symbols(s)}
        market = self._read_market(symbols) if needs_prices else None
        try:
            with self.db.transaction() as s:
                record = s.get_one(SignalRecord, signal_id)
                quote = None if market is None else market.quotes.get(record.symbol)
                verdict = self.validator.check(s, record, quote)
                if verdict.retry:
                    return False
                if not verdict.valid:
                    self._reject(s, record, verdict.code, verdict.detail)
                    return True
                decision = self.risk.decide(s, record, market=market, gate=gate, limits=limits)
                if decision.retry:
                    return False
                if not decision.approved:
                    self._reject(s, record, decision.code, decision.reason)
                    return True
                record.status = SignalStatus.APPROVED
        except ExchangeError as exc:
            # Trading rules of a symbol not loaded yet, and the exchange did not answer.
            self.log.warning("signal_deferred", signal=signal_id, error=str(exc))
            return False
        except IntegrityError:
            if not self._slot_taken(signal_id):
                raise
            self._slot_conflict(signal_id, limits)
            return True
        self._act(signal_id, decision)
        with self.db.transaction() as s:
            record = s.get_one(SignalRecord, signal_id)
            self._finish(s, record, SignalStatus.PROCESSED, None)
        return True

    def _act(self, signal_id: int, decision: Decision) -> None:
        if decision.position_id is None:
            raise RuntimeError("approved decision without a position")
        if decision.kind is DecisionKind.ENTRY:
            self.engine.execute_entry(decision.position_id)
        else:
            self.engine.close_position(
                decision.position_id, CloseReason.SIGNAL, signal_record_id=signal_id
            )

    def _held_symbols(self, s: Session) -> set[str]:
        """Symbols of the positions the equity is made of: they all need a price."""
        rows = s.execute(
            select(Position.symbol, Position.quantity)
            .where(Position.mode == self.mode, Position.venue == self.venue)
            .where(Position.status.in_(HELD_STATUSES))
        ).all()
        return {symbol for symbol, quantity in rows if quantity > 0}

    def _read_market(self, symbols: set[str]) -> MarketView | None:
        try:
            quotes = {symbol: self.adapter.fetch_quote(symbol) for symbol in sorted(symbols)}
            balances = self.adapter.fetch_balances()
        except ExchangeError as exc:
            self.log.warning("market_read_failed", error=str(exc))
            return None
        balance = balances.get(self.settings.quote_asset)
        free = balance.free if balance is not None else Decimal(0)
        return MarketView(quotes=quotes, free_quote=free)

    def _finish(
        self, s: Session, record: SignalRecord, status: SignalStatus, reason: str | None
    ) -> None:
        record.status = status
        record.status_reason = None if reason is None else reason[:500]
        record.processed_at = self.clock.now()

    def _reject(self, s: Session, record: SignalRecord, code: str, reason: str) -> None:
        self._finish(s, record, SignalStatus.REJECTED, reason)
        self.log.info("signal_rejected", signal=record.id, code=code, reason=reason)
        notify(
            s,
            priority=Priority.INFO,
            kind="signal",
            body=messages.signal_rejected(self.mode, record.symbol, record.strategy, reason),
            now=self.clock.now(),
            throttle_key=f"rejected:{code}:{record.strategy}"[:64],
        )

    def _slot_taken(self, signal_id: int) -> bool:
        with self.db.transaction() as s:
            record = s.get_one(SignalRecord, signal_id)
            active = s.scalars(
                select(Position.id)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.strategy == record.strategy, Position.symbol == record.symbol)
                .where(Position.status != PositionStatus.CLOSED)
                .limit(1)
            ).first()
        return active is not None

    def _slot_conflict(self, signal_id: int, limits: RiskLimits) -> None:
        """The unique index stopped a second position on a slot the checks saw free (I2)."""
        with self.db.transaction() as s:
            record = s.get_one(SignalRecord, signal_id)
            self.log.error("slot_conflict", signal=signal_id, symbol=record.symbol)
            self.risk.record_rejection(s, record, limits, "position_exists", SLOT_TAKEN)
            self._finish(s, record, SignalStatus.REJECTED, SLOT_TAKEN)
            notify(
                s,
                priority=Priority.CRITICAL,
                kind="signal",
                body=messages.slot_conflict(self.mode, record.symbol, record.strategy),
                now=self.clock.now(),
                throttle_key=f"slot:{record.strategy}:{record.symbol}"[:64],
            )

    def _fail(self, signal_id: int) -> None:
        with self.db.transaction() as s:
            record = s.get_one(SignalRecord, signal_id)
            if record.status is SignalStatus.RECEIVED:  # failed while deciding: nothing sent
                close = record.action is Action.CLOSE
                priority = Priority.CRITICAL if close else Priority.WARNING
                body = messages.signal_failed(
                    self.mode, record.symbol, record.strategy, close=close
                )
                throttle: str | None = f"failed:{record.strategy}:{record.symbol}"[:64]
            elif record.status is SignalStatus.APPROVED:  # failed while acting: order unsure
                self.reconcile_needed = True
                priority = Priority.CRITICAL
                body = messages.execution_failed(self.mode, record.symbol, record.strategy)
                throttle = None
            else:
                return
            self._finish(s, record, SignalStatus.ERROR, "errore interno")
            notify(
                s,
                priority=priority,
                kind="signal",
                body=body,
                now=self.clock.now(),
                throttle_key=throttle,
            )
