"""Risk Manager (docs/ARCHITECTURE.md §5.3): every order of the bot is decided here.

An entry is checked in order: system state, long only, one position per strategy
and symbol (and nothing unresolved or frozen on the symbol), size from risk,
portfolio limits, exchange filters. A close reduces risk: it is approved whenever
the strategy has an open position to close, kill switch included.

Every decision, approved or not, is saved with all the inputs it used. An approved
entry is saved together with its ``opening`` position and its ``intent`` order, in
the caller's transaction: all three exist, or none.

Nothing here talks to the exchange: prices and the free balance are read by the
caller, before the transaction, and passed in.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.config.settings import RiskLimits, Settings, limits_hash
from ksb.core.enums import (
    Action,
    EntryOrderType,
    OrderRole,
    OrderSide,
    OrderType,
    PositionSide,
    PositionStatus,
    TimeInForce,
)
from ksb.core.ids import client_order_id
from ksb.core.numbers import derived, floor_to_step
from ksb.core.timeutil import Clock
from ksb.db.models import Order, Position, RiskDecision, SignalRecord
from ksb.db.session import system_state
from ksb.execution.adapters.base import Quote
from ksb.execution.health import RulesBook
from ksb.execution.orders import UNRESOLVED, OrderDesk
from ksb.observability import messages
from ksb.observability.audit import jsonable
from ksb.portfolio.equity import MissingPrice, check_losses, value_portfolio
from ksb.risk.sizing import SizeRequest, entry_limit_price, size_position

ZERO = Decimal(0)
HUNDRED = Decimal(100)

BUDGET_TEXT = {
    "trade": "rischio per trade",
    "open_risk": "rischio aperto totale al massimo",
    "daily": "budget di perdita delle 24 ore esaurito",
    "weekly": "budget di perdita dei 7 giorni esaurito",
    "drawdown": "margine dal limite di drawdown esaurito",
}
LIMIT_TEXT = {
    "risk": "budget di rischio",
    "notional": "notional massimo",
    "cash": "liquidità",
    "max_qty": "quantità massima del simbolo",
}


class DecisionKind(StrEnum):
    ENTRY = "entry"
    CLOSE = "close"


@dataclass(frozen=True, slots=True)
class Decision:
    kind: DecisionKind
    approved: bool
    retry: bool = False  # nothing decided: prices missing, look again at the next pass
    code: str = ""  # stable reason code, for grouping notifications
    reason: str = ""  # Italian, shown to the user when not approved
    decision_id: int | None = None
    position_id: int | None = None


@dataclass(frozen=True, slots=True)
class MarketView:
    """Prices and the free balance of the quote asset, read just before the decision."""

    quotes: Mapping[str, Quote]
    free_quote: Decimal


@dataclass(frozen=True, slots=True)
class Gate:
    """Blocks decided outside the Risk Manager."""

    reconciled: bool = True  # a reconciliation has completed since the start
    exchange_ok: bool = True  # the circuit breaker is closed
    blocked_symbols: frozenset[str] = frozenset()  # from the last reconciliation


class _Rejected(Exception):
    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class _Retry(Exception):
    pass


@dataclass
class _Trace:
    """Checks and inputs of one decision, saved with it."""

    checks: list[dict[str, Any]] = field(default_factory=list)
    inputs: dict[str, Any] = field(default_factory=dict)

    def passed(self, check: str, detail: str = "") -> None:
        self.checks.append({"check": check, "passed": True, "detail": detail})

    def fail(self, check: str, code: str, reason: str) -> _Rejected:
        self.checks.append({"check": check, "passed": False, "detail": reason})
        return _Rejected(code, reason)


@dataclass(frozen=True, slots=True)
class _InFlight:
    """Entries sent but not executed yet (an entry given up as not found keeps its slot
    for a while): their risk and cash stay reserved."""

    risk: Decimal
    cash: Decimal
    exposure: Mapping[str, Decimal]


class RiskManager:
    def __init__(
        self, *, settings: Settings, rules: RulesBook, desk: OrderDesk, clock: Clock
    ) -> None:
        self.settings = settings
        self.sizing = settings.sizing
        self.rules = rules
        self.desk = desk
        self.mode = desk.mode
        self.venue = desk.venue
        self.clock = clock
        self.fee_rate = settings.sizing.fee_rate_pct / HUNDRED
        self.stop_slippage = settings.sizing.stop_slippage_pct / HUNDRED
        self.stop_limit_buffer = settings.execution.stop_limit_buffer_pct / HUNDRED

    def decide(
        self,
        s: Session,
        record: SignalRecord,
        *,
        market: MarketView | None,
        gate: Gate,
        limits: RiskLimits,
    ) -> Decision:
        trace = _Trace()
        kind = DecisionKind.CLOSE if record.action is Action.CLOSE else DecisionKind.ENTRY
        try:
            if kind is DecisionKind.CLOSE:
                position_id = self._close(s, record, trace)
                decision = self._save(s, record, trace, limits, approved=True)
                return Decision(kind, True, decision_id=decision.id, position_id=position_id)
            return self._entry(s, record, market, gate, limits, trace)
        except _Retry:
            return Decision(kind, approved=False, retry=True)
        except _Rejected as rejection:
            decision = self._save(s, record, trace, limits, approved=False)
            return Decision(
                kind, False, code=rejection.code, reason=rejection.reason, decision_id=decision.id
            )

    def record_rejection(
        self, s: Session, record: SignalRecord, limits: RiskLimits, code: str, reason: str
    ) -> None:
        """Save a refusal decided outside ``decide`` (the database refused the position)."""
        trace = _Trace()
        trace.fail("one_position", code, reason)
        self._save(s, record, trace, limits, approved=False)

    # ------------------------------------------------------------------ close

    def _close(self, s: Session, record: SignalRecord, trace: _Trace) -> int:
        position = s.scalars(
            select(Position)
            .where(Position.mode == self.mode, Position.venue == self.venue)
            .where(Position.strategy == record.strategy, Position.symbol == record.symbol)
            .where(Position.status != PositionStatus.CLOSED)
        ).first()
        if position is None:
            raise trace.fail("position", "nothing_to_close", "nessuna posizione da chiudere")
        if position.status is PositionStatus.OPENING:
            raise trace.fail("position", "entry_in_progress", "l'ingresso è ancora in corso")
        if position.status is PositionStatus.NEEDS_ATTENTION:
            raise trace.fail("position", "needs_attention", "la posizione va controllata a mano")
        trace.passed("position", f"posizione {position.id}")
        trace.inputs.update(position_id=position.id, quantity=position.quantity)
        return position.id

    # ------------------------------------------------------------------ entry

    def _entry(
        self,
        s: Session,
        record: SignalRecord,
        market: MarketView | None,
        gate: Gate,
        limits: RiskLimits,
        trace: _Trace,
    ) -> Decision:
        trace.inputs["limits"] = limits.model_dump(mode="json")
        self._check_system(s, gate, trace)
        if record.action is not Action.BUY:
            raise trace.fail("long_only", "long_only", "su spot solo posizioni long")
        trace.passed("long_only")
        self._check_symbol(s, record, gate, trace)
        if market is None or record.symbol not in market.quotes:
            raise _Retry
        try:
            valuation = value_portfolio(
                s,
                self.mode,
                market.quotes,
                fee_rate=self.fee_rate,
                stop_slippage=self.stop_slippage,
                venue=self.venue,
            )
        except MissingPrice:
            raise _Retry from None
        now = self.clock.now()
        losses = check_losses(s, self.mode, now, valuation, limits)
        equity = valuation.equity
        flight = self._in_flight(s)
        open_risk = valuation.open_risk + flight.risk
        base = record.symbol.split("/")[0]
        trace.inputs.update(
            equity=equity,
            bot_cash=valuation.cash,
            free_quote=market.free_quote,
            open_risk=open_risk,
            in_flight_risk=flight.risk,
            loss_24h=losses.loss_24h,
            loss_7d=losses.loss_7d,
            drawdown_pct=losses.drawdown_pct,
            exposure=valuation.exposure(base) + flight.exposure.get(base, ZERO),
        )
        if equity <= 0:
            raise trace.fail("equity", "no_capital", "nessun capitale assegnato al bot")

        positions = self._count_positions(s)
        if positions >= limits.max_open_positions:
            raise trace.fail(
                "positions",
                "max_positions",
                f"già {positions} posizioni aperte (massimo {limits.max_open_positions})",
            )
        trace.passed("positions", str(positions))

        budgets = {
            "trade": equity * limits.risk_per_trade_pct / HUNDRED,
            "open_risk": equity * limits.max_open_risk_pct / HUNDRED - open_risk,
            "daily": losses.budgets["daily"] - flight.risk,
            "weekly": losses.budgets["weekly"] - flight.risk,
            "drawdown": losses.budgets["drawdown"] - flight.risk,
        }
        binding = min(budgets, key=lambda name: budgets[name])
        trace.inputs["budgets"] = budgets
        if "drawdown" in losses.breaches:
            # Beyond the limit, or with no position and less than half a trade above the
            # floor: the engine and the guardian lock the bot at their next check.
            raise trace.fail("risk_budget", "budget_drawdown", BUDGET_TEXT["drawdown"])
        if budgets[binding] <= 0:
            raise trace.fail("risk_budget", f"budget_{binding}", BUDGET_TEXT[binding])
        trace.passed("risk_budget", binding)

        exposure_room = equity * limits.max_asset_exposure_pct / HUNDRED - trace.inputs["exposure"]
        if exposure_room <= 0:
            raise trace.fail("exposure", "max_exposure", f"esposizione su {base} già al massimo")
        trace.passed("exposure")
        reserve = equity * self.sizing.cash_reserve_pct / HUNDRED
        cash = min(valuation.cash - flight.cash, market.free_quote) - reserve
        trace.inputs.update(cash_reserve=reserve, cash=cash)
        if cash <= 0:
            raise trace.fail("cash", "no_cash", "liquidità insufficiente")
        trace.passed("cash")

        rules = self.rules.get(record.symbol)
        quote = market.quotes[record.symbol]
        if record.stop_loss is None:
            raise trace.fail("prices", "no_stop", "stop mancante")
        stop = floor_to_step(record.stop_loss, rules.tick_size)
        signal_limit = record.price if record.order_type is EntryOrderType.LIMIT else None
        limit = entry_limit_price(
            quote.ask,
            limits.max_entry_slippage_pct / HUNDRED,
            rules.tick_size,
            signal_limit=signal_limit,
        )
        trace.inputs.update(bid=quote.bid, ask=quote.ask, limit_price=limit, stop=stop)
        if stop >= limit:
            raise trace.fail("prices", "below_stop", "il prezzo è già sotto lo stop")
        if record.take_profit is not None and record.take_profit <= quote.ask:
            raise trace.fail("prices", "target_reached", "il target è già stato raggiunto")
        trace.passed("prices")

        # A stop-limit can execute up to its buffer below the trigger: size for that.
        slippage = (
            self.stop_slippage
            if rules.stop_market_allowed
            else max(self.stop_slippage, self.stop_limit_buffer)
        )
        size = size_position(
            SizeRequest(
                limit_price=limit,
                stop=stop,
                risk_budget=budgets[binding],
                notional_cap=min(equity * limits.max_notional_pct / HUNDRED, exposure_room),
                cash=cash,
                fee_rate=self.fee_rate,
                stop_slippage=slippage,
            ),
            rules,
        )
        trace.inputs.update(
            unit_loss=size.unit_loss, candidates=size.candidates, limited_by=size.limited_by
        )
        if size.quantity == 0:
            raise trace.fail(
                "exchange_filters",
                "below_minimum",
                f"size sotto il minimo dell'exchange (limitata da: {LIMIT_TEXT[size.limited_by]})",
            )
        trace.passed("exchange_filters", f"quantità {size.quantity}")

        risk = derived(size.risk)
        decision = self._save(
            s,
            record,
            trace,
            limits,
            approved=True,
            equity=derived(equity),
            risk_amount=risk,
            risk_pct=derived(risk * HUNDRED / equity),
            quantity=size.quantity,
            entry_price=limit,
            stop_loss=stop,
            take_profit=record.take_profit,
            notional=derived(size.quantity * limit),
        )
        position = Position(
            mode=self.mode,
            venue=self.venue,
            strategy=record.strategy,
            symbol=record.symbol,
            side=PositionSide.LONG,
            status=PositionStatus.OPENING,
            stop_loss=stop,
            initial_stop_loss=stop,
            take_profit=record.take_profit,
            trailing_stop_pct=record.trailing_stop_pct,
            risk_amount=risk,
            open_signal_id=record.id,
            risk_decision_id=decision.id,
        )
        s.add(position)
        s.flush()  # the unique index on active slots fires here
        self.desk.create(
            s,
            position,
            role=OrderRole.ENTRY,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            quantity=size.quantity,
            client_order_id=client_order_id(self.mode, OrderRole.ENTRY),
            price=limit,
            time_in_force=TimeInForce.IOC,
        )
        return Decision(DecisionKind.ENTRY, True, decision_id=decision.id, position_id=position.id)

    def _check_system(self, s: Session, gate: Gate, trace: _Trace) -> None:
        state = system_state(s)
        now = self.clock.now()
        if state.mode is not self.mode:
            raise trace.fail("system", "mode_changed", "modalità cambiata: serve un riavvio")
        if state.paused:
            raise trace.fail("system", "paused", "bot in pausa")
        if state.locked:
            raise trace.fail("system", "drawdown_lock", "blocco per drawdown: sblocco solo a mano")
        if state.halted_until is not None and now < state.halted_until:
            until = messages.local_time(state.halted_until)
            raise trace.fail("system", "kill_switch", f"kill switch attivo fino al {until}")
        if not gate.reconciled:
            raise trace.fail("system", "reconciling", "riconciliazione non ancora completata")
        if not gate.exchange_ok:
            raise trace.fail("system", "exchange_errors", "troppi errori dall'exchange")
        trace.passed("system")

    def _check_symbol(self, s: Session, record: SignalRecord, gate: Gate, trace: _Trace) -> None:
        """No pyramiding, and nothing unresolved or frozen on the symbol."""
        taken = s.scalars(
            select(Position.id)
            .where(Position.mode == self.mode, Position.venue == self.venue)
            .where(Position.strategy == record.strategy, Position.symbol == record.symbol)
            .where(Position.status != PositionStatus.CLOSED)
            .limit(1)
        ).first()
        if taken is not None:
            raise trace.fail(
                "one_position", "position_exists", "c'è già una posizione della strategia"
            )
        unresolved = s.scalars(
            select(Order.id)
            .where(Order.mode == self.mode, Order.venue == self.venue)
            .where(Order.symbol == record.symbol, Order.status.in_(UNRESOLVED))
            .limit(1)
        ).first()
        frozen = s.scalars(
            select(Position.id)
            .where(Position.mode == self.mode, Position.venue == self.venue)
            .where(Position.symbol == record.symbol)
            .where(Position.status == PositionStatus.NEEDS_ATTENTION)
            .limit(1)
        ).first()
        if unresolved is not None or frozen is not None or record.symbol in gate.blocked_symbols:
            raise trace.fail(
                "symbol", "symbol_blocked", "simbolo bloccato finché la situazione non è chiara"
            )
        trace.passed("one_position")

    # ------------------------------------------------------------------ helpers

    def _count_positions(self, s: Session) -> int:
        return len(
            s.scalars(
                select(Position.id)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status != PositionStatus.CLOSED)
            ).all()
        )

    def _in_flight(self, s: Session) -> _InFlight:
        rows = s.execute(
            select(Position.symbol, Position.quantity, Position.risk_amount, RiskDecision.notional)
            .join(RiskDecision, RiskDecision.id == Position.risk_decision_id, isouter=True)
            .where(Position.mode == self.mode, Position.venue == self.venue)
            .where(Position.status == PositionStatus.OPENING)
        ).all()
        risk = ZERO
        cash = ZERO
        exposure: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for symbol, quantity, risk_amount, notional in rows:
            if quantity > 0:
                continue  # already valued with the open positions
            risk += risk_amount or ZERO
            cash += (notional or ZERO) * (1 + self.fee_rate)
            exposure[symbol.split("/")[0]] += notional or ZERO
        return _InFlight(risk, cash, exposure)

    def _save(
        self,
        s: Session,
        record: SignalRecord,
        trace: _Trace,
        limits: RiskLimits,
        *,
        approved: bool,
        **values: Any,
    ) -> RiskDecision:
        decision = RiskDecision(
            mode=self.mode,
            signal_id=record.id,
            approved=approved,
            checks=jsonable(trace.checks),
            inputs=jsonable(trace.inputs),
            config_hash=limits_hash(limits, self.sizing),
            **values,
        )
        s.add(decision)
        s.flush()
        return decision


def record_manual_close(
    s: Session, *, command_id: int, position: Position, limits: RiskLimits, settings: Settings
) -> RiskDecision:
    """A close asked from Telegram (/close, /closeall): approved like a close signal."""
    decision = RiskDecision(
        mode=position.mode,
        command_id=command_id,
        approved=True,
        checks=[
            {"check": "command", "passed": True, "detail": "chiusura manuale da Telegram"},
            {"check": "position", "passed": True, "detail": f"posizione {position.id}"},
        ],
        inputs=jsonable({"position_id": position.id, "quantity": position.quantity}),
        config_hash=limits_hash(limits, settings.sizing),
    )
    s.add(decision)
    s.flush()
    return decision
