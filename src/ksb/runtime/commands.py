"""Commands from Telegram that need the exchange, executed by the engine.

The engine is the only process that sends orders, so /close, /closeall, /cancel,
/mode and the /resume that lifts a kill switch go through it: the telegram process
writes a ``queued`` row in ``commands``, expiring 60 seconds after it was given or
confirmed, and the engine takes the queued ones at each pass, oldest first, and
writes the outcome. Taking a command and expiring it are conditional updates of
its status, so a command is either executed once or expired, never both: a
/closeall left in the queue for an hour does not run when the engine comes back.

- close / closeall: market sale of the bot's positions. Exits are always allowed,
  whatever blocks new entries;
- cancel: one entry order of the bot. Stops and targets are never cancelled alone,
  the position would be left without protection: /close removes them with it;
- mode: the exchange of the new mode must answer and list the basket first, then
  the mode changes as with ``ksb mode`` (nothing open in the current mode). The
  engine then stops and is built again for the new mode; the guardian follows;
- resume: lifts the pause, the kill switch and, after a double confirmation, the
  drawdown lock, and restarts from the current equity every loss limit still
  crossed, or it would trip again at the next check. A block that appeared after
  the user looked is not lifted: they must see it and confirm it.

A command left ``executing`` by an engine that stopped half-way is marked failed
at the next start: the closes it started are carried on by the engine anyway.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update

from ksb.config.settings import Settings
from ksb.core.enums import (
    ENGINE_COMMANDS,
    TERMINAL_ORDER_STATUSES,
    CloseReason,
    CommandName,
    CommandStatus,
    Mode,
    OrderRole,
    PositionStatus,
)
from ksb.core.timeutil import Clock
from ksb.db.models import Command, Order, Position
from ksb.db.session import DATABASE_DOWN, Database, rows_updated, system_state
from ksb.execution.adapters.base import ExchangeError
from ksb.execution.engine import PROTECTIVE, CloseOutcome, ExecutionEngine
from ksb.observability.audit import record_event
from ksb.observability.logging import get_logger
from ksb.observability.messages import CLOSE_OUTCOME_TEXT, closes_done, num, resumed
from ksb.portfolio.equity import (
    HELD_STATUSES,
    RESET_DAILY,
    RESET_PEAK,
    RESET_WEEKLY,
    MissingPrice,
    allocated_capital,
    check_losses,
    value_portfolio,
    write_reset,
)
from ksb.risk.limits import current_limits
from ksb.risk.manager import record_manual_close
from ksb.runtime import admin
from ksb.runtime.errors import StartupRefused

ACTOR = "engine"
BATCH = 10
HUNDRED = Decimal(100)
CLOSED_OK = frozenset({CloseOutcome.CLOSED, CloseOutcome.SETTLING, CloseOutcome.ALREADY_CLOSED})
INTERRUPTED = "interrotto: l'engine si è fermato durante l'esecuzione"
INTERNAL_ERROR = "Errore interno durante l'esecuzione: dettagli nei log."
RESTARTED_TEXT = {
    RESET_DAILY: "perdita su 24 ore",
    RESET_WEEKLY: "perdita su 7 giorni",
    RESET_PEAK: "massimo dell'equity per il drawdown",
}


@dataclass(frozen=True, slots=True)
class Outcome:
    ok: bool
    text: str  # Italian, shown to the user as the answer to the command


def _refused(text: str) -> Outcome:
    return Outcome(False, text)


class CommandExecutor:
    def __init__(
        self,
        *,
        db: Database,
        engine: ExecutionEngine,
        settings: Settings,
        clock: Clock,
        check_mode: Callable[[Mode], None],
    ) -> None:
        """``check_mode`` raises ``StartupRefused`` or ``ExchangeError`` when the exchange
        of a mode is not ready (keys missing, symbols not listed, no answer)."""
        self.db = db
        self.engine = engine
        self.settings = settings
        self.clock = clock
        self.check_mode = check_mode
        self.mode = engine.mode
        self.venue = engine.venue
        self.adapter = engine.adapter
        self.fee_rate = settings.sizing.fee_rate_pct / HUNDRED
        self.stop_slippage = settings.sizing.stop_slippage_pct / HUNDRED
        self.log = get_logger("commands")
        self.switched_to: Mode | None = None  # set by /mode: the engine must restart
        self.reconcile_needed = False  # a close or a cancel failed half-way

    # ================================================================== queue

    def recover(self) -> int:
        """At startup: commands left ``executing`` by a previous engine are marked failed."""
        now = self.clock.now()
        with self.db.transaction() as s:
            return rows_updated(
                s,
                update(Command)
                .where(Command.status == CommandStatus.EXECUTING)
                .values(status=CommandStatus.FAILED, finished_at=now, error=INTERRUPTED),
            )

    def run(self) -> int:
        """Execute the queued commands that have not expired. Returns how many ran."""
        now = self.clock.now()
        with self.db.transaction() as s:
            ids = list(
                s.scalars(
                    select(Command.id)
                    .where(Command.status == CommandStatus.QUEUED)
                    .where(Command.name.in_(sorted(ENGINE_COMMANDS)))
                    .where(Command.expires_at > now)
                    .order_by(Command.id)
                    .limit(BATCH)
                )
            )
        executed = 0
        for command_id in ids:
            if self.switched_to is not None:
                break  # the rest waits for the engine of the new mode
            if self._claim(command_id):
                self._execute(command_id)
                executed += 1
        return executed

    def _claim(self, command_id: int) -> bool:
        now = self.clock.now()
        with self.db.transaction() as s:
            claimed = rows_updated(
                s,
                update(Command)
                .where(Command.id == command_id)
                .where(Command.status == CommandStatus.QUEUED)
                .where(Command.expires_at > now)
                .values(status=CommandStatus.EXECUTING, started_at=now),
            )
        return claimed == 1

    def _execute(self, command_id: int) -> None:
        with self.db.transaction() as s:
            command = s.get_one(Command, command_id)
            name, args, user_id = command.name, dict(command.args or {}), command.user_id
            # Two taps: the telegram process asked for them, and the first one was recorded.
            twice = (
                command.requires_confirmation
                and command.confirmed_at is not None
                and args.get("confirmations") == 2
            )
        actor = f"telegram:{user_id}"
        self.log.info("command_started", command=command_id, name=name, args=args)
        try:
            outcome = self._dispatch(command_id, CommandName(name), args, actor, twice=twice)
        except DATABASE_DOWN:
            raise
        except Exception:
            self.log.exception("command_failed", command=command_id, name=name)
            self.reconcile_needed = True
            outcome = _refused(INTERNAL_ERROR)
        now = self.clock.now()
        with self.db.transaction() as s:
            command = s.get_one(Command, command_id)
            command.status = CommandStatus.DONE if outcome.ok else CommandStatus.FAILED
            command.finished_at = now
            command.result = {"text": outcome.text}
            command.error = None if outcome.ok else outcome.text[:500]
            record_event(
                s,
                actor=actor,
                event_type="command_executed",
                mode=self.mode,
                entity_type="command",
                entity_id=command_id,
                data={"name": name, "args": args, "ok": outcome.ok, "result": outcome.text},
                ts=now,
            )
        self.log.info("command_finished", command=command_id, name=name, ok=outcome.ok)

    def _dispatch(
        self,
        command_id: int,
        name: CommandName,
        args: dict[str, Any],
        actor: str,
        *,
        twice: bool = False,
    ) -> Outcome:
        if name is CommandName.CLOSE:
            return self._close(command_id, str(args.get("symbol", "")))
        if name is CommandName.CLOSE_ALL:
            return self._close(command_id, None)
        if name is CommandName.CANCEL:
            return self._cancel(args.get("order_id"))
        if name is CommandName.MODE:
            return self._mode(args.get("target"), actor, confirmed_twice=twice)
        if name is CommandName.RESUME:
            return self._resume(args, actor)
        raise ValueError(f"not an engine command: {name}")

    # ================================================================== close

    def _close(self, command_id: int, symbol: str | None) -> Outcome:
        """Sell the bot's positions on ``symbol`` (all of them with None) at market."""
        with self.db.transaction() as s:
            query = (
                select(Position)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status.in_(HELD_STATUSES))
                .order_by(Position.id)
            )
            if symbol is not None:
                query = query.where(Position.symbol == symbol)
            positions = list(s.scalars(query))
            limits = current_limits(s, self.settings)
            for position in positions:
                if position.status is PositionStatus.OPEN:
                    record_manual_close(
                        s,
                        command_id=command_id,
                        position=position,
                        limits=limits,
                        settings=self.settings,
                    )
            rows = [(p.id, p.symbol, p.strategy, p.status) for p in positions]
        if not rows:
            where = f" su {symbol}" if symbol is not None else ""
            return Outcome(True, f"Nessuna posizione del bot da chiudere{where}.")
        lines: list[str] = []
        ok = True
        for position_id, position_symbol, strategy, status in rows:
            key = self._close_one(position_id, status)
            ok = ok and key in CLOSED_OK
            lines.append(f"{position_symbol} ({strategy}): {CLOSE_OUTCOME_TEXT[key]}")
        with self.db.transaction() as s:
            allowed = system_state(s).entries_allowed(self.clock.now())
        return Outcome(ok, closes_done(lines, entries_allowed=allowed, all_positions=not symbol))

    def _close_one(self, position_id: int, status: PositionStatus) -> str:
        if status is PositionStatus.OPENING:
            return CloseOutcome.BUSY.value
        if status is PositionStatus.NEEDS_ATTENTION:
            return CloseOutcome.NEEDS_ATTENTION.value
        if status is PositionStatus.CLOSING:
            return "closing"  # the engine carries it on at every poll
        try:
            return self.engine.close_position(position_id, CloseReason.MANUAL).value
        except DATABASE_DOWN:
            raise
        except Exception:
            self.log.exception("manual_close_failed", position=position_id)
            self.reconcile_needed = True
            return "error"

    # ================================================================== cancel

    def _cancel(self, raw_id: Any) -> Outcome:
        if not isinstance(raw_id, int) or isinstance(raw_id, bool):
            return _refused("Numero d'ordine non valido.")
        with self.db.transaction() as s:
            order = s.get(Order, raw_id)
            if order is None or order.mode is not self.mode or order.venue != self.venue:
                return _refused(f"Ordine {raw_id} non trovato in modalità {self.mode.value}.")
            if order.role in PROTECTIVE:
                return _refused(
                    f"L'ordine {raw_id} protegge la posizione su {order.symbol}: da solo non lo "
                    f"cancello, resterebbe senza stop. Per uscire usa /close {order.symbol}."
                )
            if order.role is OrderRole.EXIT:
                return _refused(f"L'ordine {raw_id} è una vendita in corso: non si annulla.")
            if order.status in TERMINAL_ORDER_STATUSES:
                return _refused(f"L'ordine {raw_id} è già concluso ({order.status.value}).")
            position_id, symbol = order.position_id, order.symbol
        cancelled = self.engine.desk.cancel([raw_id])
        self.engine.finish_entry(position_id)  # opens what was filled, or closes the slot
        if not cancelled:
            return _refused(
                f"Cancellazione dell'ordine {raw_id} non confermata dall'exchange: "
                "lo ricontrollo al prossimo giro. Vedi /orders."
            )
        return Outcome(True, f"Ordine {raw_id} ({symbol}) cancellato.")

    # ================================================================== mode

    def _mode(self, raw_target: Any, actor: str, *, confirmed_twice: bool = False) -> Outcome:
        try:
            target = Mode(raw_target)
        except ValueError:
            return _refused("Modalità non valida.")
        if target is self.mode:
            return Outcome(True, f"La modalità è già {target.value}.")
        if target is Mode.LIVE and not confirmed_twice:
            return _refused("Il passaggio a live richiede due conferme: usa /mode live.")
        with self.db.transaction() as s:
            positions, orders = admin.open_items(s, self.mode)
        if positions or orders:
            return _refused(
                f"In modalità {self.mode.value} ci sono ancora {positions} posizioni e "
                f"{orders} ordini aperti: chiudili prima di cambiare modalità (/closeall)."
            )
        try:
            self.check_mode(target)
        except (StartupRefused, ExchangeError) as exc:
            return _refused(f"Modalità non cambiata: {target.value} non è pronta ({exc}).")
        try:
            admin.switch_mode(self.db, target, actor=actor, clock=self.clock)
        except admin.Refused as exc:
            return _refused(f"Modalità non cambiata: {exc}.")
        self.switched_to = target
        capital = ""
        if target is Mode.LIVE:
            with self.db.transaction() as s:
                allocated = allocated_capital(s, Mode.LIVE)
            capital = (
                f" Capitale assegnato al bot in live: {num(allocated)} "
                f"{self.settings.quote_asset}. Il bot apre posizioni solo con questo: "
                "cambialo dal server con 'ksb capital deposit IMPORTO'."
            )
        return Outcome(
            True,
            f"Modalità cambiata: {self.mode.value} → {target.value}. L'engine riparte in "
            f"{target.value} con una riconciliazione; il guardian si adegua da solo.{capital}",
        )

    # ================================================================== resume

    def _resume(self, args: dict[str, Any], actor: str) -> Outcome:
        saw_pause = args.get("pause") is True
        saw_halt = args.get("halt") is True
        saw_drawdown = args.get("drawdown") is True
        with self.db.transaction() as s:
            rows = s.execute(
                select(Position.symbol, Position.quantity)
                .where(Position.mode == self.mode, Position.venue == self.venue)
                .where(Position.status.in_(HELD_STATUSES))
            ).all()
        symbols = sorted({symbol for symbol, quantity in rows if quantity > 0})
        try:
            quotes = {symbol: self.adapter.fetch_quote(symbol) for symbol in symbols}
        except ExchangeError as exc:
            return _refused(f"Prezzi non disponibili ({exc}): nessun blocco tolto, riprova.")
        now = self.clock.now()
        with self.db.transaction() as s:
            state = system_state(s, for_update=True)
            limits = current_limits(s, self.settings)
            try:
                valuation = value_portfolio(
                    s,
                    self.mode,
                    quotes,
                    fee_rate=self.fee_rate,
                    stop_slippage=self.stop_slippage,
                    venue=self.venue,
                )
            except MissingPrice:
                return _refused("Una posizione si è aperta proprio ora: riprova /resume.")
            check = check_losses(s, self.mode, now, valuation, limits)
            halted = state.halted_until is not None and now < state.halted_until
            windows = {"daily", "weekly"} & set(check.breaches)
            if (state.locked or "drawdown" in check.breaches) and not saw_drawdown:
                return _refused(
                    "Il blocco per drawdown è scattato: per riprendere serve /resume con la "
                    "doppia conferma. Nessun blocco tolto."
                )
            if (halted or windows) and not saw_halt:
                return _refused(
                    "Il kill switch è scattato nel frattempo: ripeti /resume per vederlo e "
                    "confermare. Nessun blocco tolto."
                )
            flags = "".join(
                flag
                for flag, crossed in (
                    (RESET_DAILY, "daily" in windows),
                    (RESET_WEEKLY, "weekly" in windows),
                    (RESET_PEAK, "drawdown" in check.breaches),
                )
                if crossed
            )
            lifted: list[str] = []
            if state.paused and saw_pause:
                state.paused = False
                lifted.append("pausa")
            if halted:
                state.halted_until = None
                state.halt_reason = None
                lifted.append("kill switch")
            if state.locked:
                state.locked = False
                state.lock_reason = None
                lifted.append("blocco per drawdown")
            if not lifted and not flags:
                still = ["pausa"] if state.paused else []
                text = "Nessun blocco da togliere"
                return Outcome(True, text + (": resta la pausa." if still else "."))
            state.updated_by = actor
            if flags:
                write_reset(s, self.mode, now, valuation, check, flags=flags)
            record_event(
                s,
                actor=actor,
                event_type="resumed",
                mode=self.mode,
                data={"lifted": lifted, "restarted": flags, "equity": valuation.equity},
                ts=now,
            )
            still = ["pausa (data dopo la tua richiesta)"] if state.paused else []
        restarted = [RESTARTED_TEXT[flag] for flag in flags]
        return Outcome(True, resumed(lifted or ["nessun blocco"], restarted, still))
