"""The telegram process: the user's commands, their confirmations, the notifications.

- Access: only private chats with the users in ``telegram.allowed_user_ids``. Every
  other update is dropped before any handler and logged (once a minute per sender).
- Reading commands answer from the database. A change is either made here (the pause;
  after a confirmation the unpause, a risk limit, a strategy switched on; a strategy is
  switched off at once) or queued for the engine (close, closeall, cancel, mode,
  resume): the engine is the only process with the exchange keys. See actions.py and
  runtime/commands.py.
- Confirmations: buttons with a one-time token, valid 60 seconds and only for the user
  who gave the command. Lifting the drawdown lock and the switch to live take two; the
  engine refuses a switch to live whose command does not record both.
- A command that reaches the bot more than 60 seconds after it was sent (the bot or
  the network was down) is ignored, except /pause: an old tap must not act.
- Notifications: the outbox goes to every allowed user, oldest first. Messages close
  together leave as one: INFO waits up to 5 seconds for company, WARNING and CRITICAL
  leave at once with whatever is waiting. Network errors are retried with a growing
  pause; a message Telegram refuses (the user blocked the bot) is not.
- Daily report at ``telegram.daily_report_time`` (Europe/Rome), once a day.
- Heartbeat ``telegram`` every 10 seconds: the guardian warns, directly, if it stops.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import warnings
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import time as clock_time
from datetime import timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, ParamSpec, Protocol, TypeVar

from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
    Update,
)
from telegram.constants import ChatType
from telegram.error import (
    BadRequest,
    ChatMigrated,
    Forbidden,
    InvalidToken,
    RetryAfter,
    TelegramError,
)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.warnings import PTBDeprecationWarning

from ksb.config.settings import ADJUSTABLE_LIMITS, Settings
from ksb.core.enums import (
    TERMINAL_ORDER_STATUSES,
    CommandName,
    CommandStatus,
    Mode,
    OrderStatus,
    Priority,
)
from ksb.core.timeutil import Clock
from ksb.db.session import DATABASE_DOWN
from ksb.observability.logging import get_logger
from ksb.runtime.errors import LockLost, StartupRefused
from ksb.runtime.locks import ProcessLock
from ksb.telegram_bot import backtests, texts
from ksb.telegram_bot.actions import (
    CONFIRM_SECONDS,
    PERIODS,
    Confirmed,
    OutboxItem,
    Panel,
    Pending,
    Step,
    StrategyView,
)

P = ParamSpec("P")
T = TypeVar("T")
Context = ContextTypes.DEFAULT_TYPE
Bot = Application[Any, Any, Any, Any, Any, Any]

MESSAGE_LIMIT = 4096  # Telegram's limit, in UTF-16 code units
STALE_SECONDS = 60
GROUP_WINDOW = timedelta(seconds=5)
OUTBOX_SECONDS = 2.0
HEARTBEAT_SECONDS = 10.0
REPORT_CHECK_SECONDS = 30.0
LOCK_RETRY_SECONDS = 5.0
CONNECT_RETRY_SECONDS = 10.0
PRICE_TIMEOUT_SECONDS = 8.0
MAX_BACKOFF_SECONDS = 300.0
FOLLOW_FAST_SECONDS = 1.0
FOLLOW_SLOW_SECONDS = 10.0
FOLLOW_FAST_FOR = 120.0
FOLLOW_GIVE_UP = 3600.0
SLOW_AFTER = timedelta(minutes=5)
STRANGER_LOG_SECONDS = 60.0
STRANGERS_TRACKED = 1000
SEND_ATTEMPTS = 3
NUMBER = re.compile(r"^\d{1,20}(\.\d{1,18})?$")  # no sign, no exponent
INTEGER = re.compile(r"^\d{1,6}$")
ORDER_ID = re.compile(r"^\d{1,9}$")  # a database key, within a 32-bit integer
FINISHED = frozenset({CommandStatus.DONE, CommandStatus.FAILED})
NOT_RUN = frozenset({CommandStatus.EXPIRED, CommandStatus.CANCELLED})

log = get_logger("telegram")


class Prices(Protocol):
    def bids(self, mode: Mode, symbols: Sequence[str]) -> dict[str, Decimal]:
        """Best bid of each symbol in ``mode``; a symbol without a price is left out."""
        ...


class BacktestRunner(Protocol):
    async def run(
        self, strategy: str, symbol: str, timeframe: str, period: str
    ) -> backtests.Outcome: ...


class Delivery(Enum):
    SENT = "sent"
    RETRY = "retry"  # network trouble: try again later
    REFUSED = "refused"  # Telegram refused it for every user: do not retry


@dataclass(frozen=True, slots=True)
class Sent:
    delivery: Delivery
    error: str = ""
    retry_after: float | None = None


class ControlBot:
    def __init__(
        self,
        *,
        application: Bot,
        panel: Panel,
        settings: Settings,
        prices: Prices,
        backtester: BacktestRunner,
        clock: Clock,
        lock: ProcessLock,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = application
        self.panel = panel
        self.settings = settings
        self.prices = prices
        self.backtester = backtester
        self.clock = clock
        self.lock = lock
        self.monotonic = monotonic
        self.allowed = frozenset(settings.telegram.allowed_user_ids)
        self.quote = settings.quote_asset
        raw = settings.telegram.daily_report_time
        self.report_at = None if raw is None else clock_time.fromisoformat(raw)
        self.started_at = clock.now()
        self.sleep: Callable[[float], Coroutine[Any, Any, None]] = asyncio.sleep
        self._stopping = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        self._calls: set[asyncio.Future[Any]] = set()  # database calls in their threads
        self._strangers: dict[int, float] = {}
        self._outbox_failures = 0
        self._outbox_retry_at = 0.0
        self._polling_logged_at = -STRANGER_LOG_SECONDS
        self._backtesting = False
        if not self.allowed:
            raise ValueError("telegram.allowed_user_ids is empty")
        self._register()

    # ================================================================== lifecycle

    def stop(self) -> None:
        """Ask the bot to stop. Call it from the event loop's thread."""
        self._stopping.set()

    async def run(self) -> None:
        """Poll Telegram and send the outbox until ``stop``.

        Raises ``LockLost`` if another bot takes over, ``StartupRefused`` if Telegram
        rejects the token. While Telegram or the database cannot be reached, it waits.
        """
        if not await self._take_lock():
            return
        self.started_at = self.clock.now()
        loops: list[asyncio.Task[None]] = []
        try:
            if not await self._connect():
                return
            log.info("telegram_started", users=len(self.allowed))
            loops = [
                asyncio.create_task(self._loop("outbox", self.deliver, OUTBOX_SECONDS)),
                asyncio.create_task(self._loop("heartbeat", self.heartbeat, HEARTBEAT_SECONDS)),
                asyncio.create_task(self._loop("report", self.report, REPORT_CHECK_SECONDS)),
            ]
            await self._stopping.wait()
            for task in loops:
                if task.done() and not task.cancelled() and task.exception() is not None:
                    raise LockLost(str(task.exception()))
        finally:
            for task in [*loops, *self._tasks]:
                task.cancel()
            await asyncio.gather(*loops, *self._tasks, return_exceptions=True)
            await self._shutdown()
            log.info("telegram_stopped")

    async def _take_lock(self) -> bool:
        """One bot per database (two would compete for Telegram's updates). False if stopped."""
        while True:
            try:
                if await self._run(self.lock.acquire):
                    return True
                log.warning("telegram_lock_busy")
            except DATABASE_DOWN as exc:
                log.warning("database_unavailable", step="lock", error=type(exc).__name__)
            if await self._wait(LOCK_RETRY_SECONDS):
                return False

    async def _connect(self) -> bool:
        """Reach Telegram and start polling, retrying while it cannot be reached."""
        while True:
            try:
                await self.app.initialize()
                break
            except InvalidToken:
                # Not chained: the library's message contains the token.
                raise StartupRefused(
                    "Telegram rifiuta il token del bot: controlla KSB_TELEGRAM_BOT_TOKEN"
                ) from None
            except TelegramError as exc:
                log.warning("telegram_unreachable", error=type(exc).__name__)
                if await self._wait(CONNECT_RETRY_SECONDS):
                    return False
        await self.app.start()
        updater = self.app.updater
        if updater is None:
            raise RuntimeError("application built without an updater")
        await updater.start_polling(
            allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY],
            drop_pending_updates=False,  # the stale ones are answered, and ignored
            error_callback=self._polling_error,
        )
        return True

    def _polling_error(self, exc: TelegramError) -> None:
        """Telegram unreachable while polling: the library retries; one line a minute."""
        now = self.monotonic()
        if now - self._polling_logged_at >= STRANGER_LOG_SECONDS:
            self._polling_logged_at = now
            log.warning("telegram_polling_error", error=type(exc).__name__)

    async def _shutdown(self) -> None:
        updater = self.app.updater
        with suppress(Exception):
            if updater is not None and updater.running:
                await updater.stop()
        with suppress(Exception):
            if self.app.running:
                await self.app.stop()
        with suppress(Exception):
            await self.app.shutdown()
        if self._calls:  # calls of the cancelled tasks, still running in their threads
            await asyncio.wait(set(self._calls))
        with suppress(Exception):
            await self._run(self.panel.stopped, self.started_at)
        with suppress(Exception):
            await self._run(self.lock.release)

    async def _loop(
        self, name: str, step: Callable[[], Coroutine[Any, Any, None]], every: float
    ) -> None:
        while not self._stopping.is_set():
            try:
                await step()
            except LockLost:
                log.error("telegram_lock_lost")
                self._stopping.set()
                raise
            except DATABASE_DOWN as exc:
                log.warning("database_unavailable", step=name, error=type(exc).__name__)
            except Exception:
                log.exception("telegram_step_failed", step=name)
            await self._wait(every)

    async def _wait(self, seconds: float) -> bool:
        """Sleep, or less if asked to stop. True if asked to stop."""
        with suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), seconds)
        return self._stopping.is_set()

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("telegram_task_failed", exc_info=task.exception())

    async def _run(self, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """A database call, in a thread: the event loop keeps polling meanwhile.

        Cancelling the caller does not stop the thread, so the call is kept until it
        ends: the stop waits for it before the last heartbeat and the lock release.
        """
        call = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
        self._calls.add(call)
        call.add_done_callback(self._call_done)
        return await asyncio.shield(call)

    def _call_done(self, call: asyncio.Future[Any]) -> None:
        self._calls.discard(call)
        if not call.cancelled():
            call.exception()  # marked as read: asyncio would log it if the caller was cancelled

    # ================================================================== handlers

    def _register(self) -> None:
        app = self.app
        app.add_handler(TypeHandler(Update, self._gate), group=-1)
        commands: dict[str, Callable[[Update, Context], Coroutine[Any, Any, None]]] = {
            "start": self.cmd_help,
            "help": self.cmd_help,
            "status": self.cmd_status,
            "balance": self.cmd_balance,
            "positions": self.cmd_positions,
            "orders": self.cmd_orders,
            "pnl": self.cmd_pnl,
            "strategies": self.cmd_strategies,
            "risk": self.cmd_risk,
            "pause": self.cmd_pause,
            "resume": self.cmd_resume,
            "cancel": self.cmd_cancel,
            "close": self.cmd_close,
            "closeall": self.cmd_closeall,
            "mode": self.cmd_mode,
            "backtest": self.cmd_backtest,
        }
        new_messages = filters.UpdateType.MESSAGE  # an edited message is not a new command
        for name, callback in commands.items():
            app.add_handler(CommandHandler(name, callback, filters=new_messages))
        app.add_handler(MessageHandler(new_messages, self.cmd_unknown))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_error_handler(self._on_error)

    async def _gate(self, update: Update, _context: Context) -> None:
        """Group -1, before any handler: strangers, groups and old commands stop here."""
        user, chat = update.effective_user, update.effective_chat
        if user is None or user.id not in self.allowed or chat is None:
            self._ignored(update, "not_allowed")
            raise ApplicationHandlerStop
        if chat.type != ChatType.PRIVATE:
            self._ignored(update, "not_private")
            raise ApplicationHandlerStop
        message = update.message
        if message is not None and message.text and message.text.startswith("/"):
            delay = int((self.clock.now() - message.date).total_seconds())
            if delay > STALE_SECONDS and _command(message.text) != "pause":
                log.warning("telegram_stale_command", command=_command(message.text), delay=delay)
                await message.reply_text(texts.stale(delay))
                raise ApplicationHandlerStop

    def _ignored(self, update: Update, reason: str) -> None:
        user, chat = update.effective_user, update.effective_chat
        sender = user.id if user is not None else 0
        now = self.monotonic()
        last = self._strangers.get(sender)
        if last is not None and now - last < STRANGER_LOG_SECONDS:
            return
        if len(self._strangers) >= STRANGERS_TRACKED:
            self._strangers.clear()
        self._strangers[sender] = now
        log.warning(
            "telegram_update_ignored",
            reason=reason,
            user_id=sender or None,
            username=user.username if user is not None else None,
            chat_id=chat.id if chat is not None else None,
            chat_type=chat.type if chat is not None else None,
        )

    async def _on_error(self, update: object, context: Context) -> None:
        error = context.error
        if isinstance(error, DATABASE_DOWN):
            log.warning("database_unavailable", step="command", error=type(error).__name__)
            text = texts.database_down()
        else:
            log.error("telegram_handler_failed", exc_info=error)
            text = texts.error()
        if not isinstance(update, Update):
            return
        with suppress(TelegramError):
            if update.callback_query is not None:
                await update.callback_query.answer(text[:190], show_alert=True)
            elif update.effective_message is not None:
                await update.effective_message.reply_text(text)

    # ------------------------------------------------------------------ reading

    async def cmd_help(self, update: Update, _context: Context) -> None:
        mode = await self._run(self.panel.mode)
        await self._reply(update, texts.start(mode))

    async def cmd_status(self, update: Update, _context: Context) -> None:
        view = await self._run(self.panel.status)
        await self._reply(update, texts.status(view, self.quote))

    async def cmd_balance(self, update: Update, _context: Context) -> None:
        view = await self._run(self.panel.balance)
        await self._reply(update, texts.balance(view, self.quote))

    async def cmd_positions(self, update: Update, _context: Context) -> None:
        mode, rows = await self._run(self.panel.positions)
        held = sorted({p.symbol for p in rows if p.quantity > 0})
        bids = await self._bids(mode, held) if held else {}
        await self._reply(update, texts.positions(mode, rows, bids, self.quote))

    async def cmd_orders(self, update: Update, _context: Context) -> None:
        mode, rows = await self._run(self.panel.orders)
        await self._reply(update, texts.orders(mode, rows))

    async def cmd_pnl(self, update: Update, context: Context) -> None:
        args = context.args or []
        period = args[0].lower() if args else "oggi"
        if len(args) > 1 or period not in PERIODS:
            await self._reply(update, texts.pnl_usage())
            return
        view = await self._run(self.panel.pnl, period)
        await self._reply(update, texts.pnl(view, self.quote))

    async def cmd_backtest(self, update: Update, context: Context) -> None:
        args = list(context.args or [])
        if not backtests.well_formed(args):
            await self._reply(update, texts.backtest_usage())
            return
        if self._backtesting:
            await self._reply(update, texts.backtest_busy())
            return
        self._backtesting = True  # one at a time: it takes minutes of CPU
        try:
            await self._reply(update, texts.backtest_started(args))
        except BaseException:
            self._backtesting = False
            raise
        chat_id, _ = _ids(update)
        self._spawn(self._backtest(chat_id, update.effective_message, args))

    async def _backtest(self, chat_id: int, asked: Message | None, args: list[str]) -> None:
        """Run it in its process (the bot keeps answering), then send report and chart."""
        strategy, symbol, timeframe, period = args
        outcome: backtests.Outcome | None = None
        try:
            outcome = await self.backtester.run(strategy, symbol, timeframe, period)
        except Exception:
            log.exception("backtest_error")
        finally:
            self._backtesting = False
        if outcome is None:
            await self._send(chat_id, texts.backtest_failed(), reply_to=asked)
        elif outcome.timed_out:
            minutes = round(backtests.TIMEOUT_SECONDS / 60)
            await self._send(chat_id, texts.backtest_timeout(minutes), reply_to=asked)
        elif not outcome.ok:
            text = (
                texts.backtest_failed()
                if outcome.refused is None
                else texts.backtest_refused(outcome.refused)
            )
            await self._send(chat_id, text, reply_to=asked)
        else:
            for piece in split_text(outcome.text):
                await self._send(chat_id, piece, reply_to=asked)
            if outcome.chart is not None:
                await self._send_photo(chat_id, outcome.chart, texts.backtest_caption(args))

    async def cmd_unknown(self, update: Update, _context: Context) -> None:
        await self._reply(update, texts.unknown_command())

    async def _bids(self, mode: Mode, symbols: list[str]) -> dict[str, Decimal]:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self.prices.bids, mode, symbols), PRICE_TIMEOUT_SECONDS
            )
        except Exception as exc:  # no prices: the positions are shown without them
            log.warning("prices_unavailable", error=type(exc).__name__)
            return {}

    # ------------------------------------------------------------------ pause and resume

    async def cmd_pause(self, update: Update, _context: Context) -> None:
        already = await self._run(self.panel.pause, _actor(update))
        await self._reply(update, texts.paused(already=already))

    async def cmd_resume(self, update: Update, _context: Context) -> None:
        blocks = await self._run(self.panel.blocks)
        if not blocks.any:
            await self._reply(update, texts.nothing_to_resume())
            return
        halted = blocks.halted_until is not None
        if blocks.locked:
            name, confirmations = CommandName.RESUME, 2
            args = {"pause": blocks.paused, "halt": halted, "drawdown": True}
        elif halted:
            name, confirmations = CommandName.RESUME, 1
            args = {"pause": blocks.paused, "halt": True}
        else:
            name, confirmations, args = CommandName.UNPAUSE, 1, {}
        await self._ask(update, name, args, texts.resume_confirm(blocks), confirmations)

    # ------------------------------------------------------------------ risk and strategies

    async def cmd_risk(self, update: Update, context: Context) -> None:
        args = context.args or []
        if not args:
            rows = await self._run(self.panel.limits)
            await self._reply(update, texts.limits(rows))
            return
        if len(args) != 2:
            await self._reply(update, texts.risk_usage())
            return
        key, value = args[0].lower(), args[1].replace(",", ".")
        if key not in ADJUSTABLE_LIMITS:
            await self._reply(update, texts.limit_unknown(key))
            return
        integer = isinstance(getattr(self.settings.risk_limits, key), int)
        try:
            if not (INTEGER if integer else NUMBER).match(value):
                raise ValueError(value)
            before, after = await self._run(self.panel.check_limit, key, value)
        except ValueError:
            await self._reply(update, self.panel.limit_invalid(key))
            return
        if before == after:
            await self._reply(update, texts.limit_same(key, before))
            return
        question = texts.limit_confirm(key, before, after)
        await self._ask(update, CommandName.RISK, {"key": key, "value": value}, question)

    async def cmd_strategies(self, update: Update, _context: Context) -> None:
        rows = await self._run(self.panel.strategies)
        await self._reply(update, texts.strategies(rows), _strategy_keyboard(rows))

    # ------------------------------------------------------------------ engine commands

    async def cmd_close(self, update: Update, context: Context) -> None:
        args = context.args or []
        if len(args) != 1:
            await self._reply(update, texts.close_usage())
            return
        mode, rows = await self._run(self.panel.positions)
        symbol = self._symbol(args[0], {p.symbol for p in rows})
        if symbol is None:
            await self._reply(update, texts.symbol_unknown(args[0], self.settings.symbols))
            return
        mine = [p for p in rows if p.symbol == symbol]
        if not mine:
            await self._reply(update, texts.close_none(mode, symbol))
            return
        question = texts.close_confirm(symbol, mine)
        await self._ask(update, CommandName.CLOSE, {"symbol": symbol}, question)

    async def cmd_closeall(self, update: Update, _context: Context) -> None:
        mode, rows = await self._run(self.panel.positions)
        if not rows:
            await self._reply(update, texts.closeall_none(mode))
            return
        await self._ask(update, CommandName.CLOSE_ALL, {}, texts.closeall_confirm(mode, rows))

    async def cmd_cancel(self, update: Update, context: Context) -> None:
        args = context.args or []
        raw = args[0].lstrip("#") if len(args) == 1 else ""
        if not ORDER_ID.match(raw):
            await self._reply(update, texts.cancel_usage())
            return
        order_id = int(raw)
        mode, order = await self._run(self.panel.order, order_id)
        if order is None:
            await self._reply(update, texts.cancel_unknown(order_id, mode))
        elif order.role != "entry":
            await self._reply(update, texts.cancel_not_entry(order_id, order.symbol))
        elif OrderStatus(order.status) in TERMINAL_ORDER_STATUSES:
            await self._reply(update, texts.cancel_finished(order_id, order.status))
        else:
            await self._queue(update, CommandName.CANCEL, {"order_id": order_id})

    async def cmd_mode(self, update: Update, context: Context) -> None:
        args = context.args or []
        try:
            target = Mode(args[0].lower()) if len(args) == 1 else None
        except ValueError:
            target = None
        if target is None:
            await self._reply(update, texts.mode_usage())
            return
        mode, positions, orders = await self._run(self.panel.open_items)
        if target is mode:
            await self._reply(update, texts.mode_same(mode))
        elif positions or orders:
            await self._reply(update, texts.mode_open_items(mode, positions, orders))
        elif target is Mode.LIVE:
            question = texts.mode_live_confirm(mode)
            await self._ask(update, CommandName.MODE, {"target": target.value}, question, 2)
        else:
            await self._queue(update, CommandName.MODE, {"target": target.value})

    def _symbol(self, raw: str, held: set[str]) -> str | None:
        """The basket's symbol the user means: BTC, btc, BTC/USDC, BTCUSDC, BTC-USDC."""
        text = raw.upper().replace("-", "/").replace("_", "/")
        matches = [
            symbol
            for symbol in sorted(set(self.settings.symbols) | held)
            if text in (symbol, symbol.split("/")[0], symbol.replace("/", ""))
        ]
        return matches[0] if len(matches) == 1 else None

    # ------------------------------------------------------------------ confirmations

    async def _ask(
        self,
        update: Update,
        name: CommandName,
        args: dict[str, Any],
        question: str,
        confirmations: int = 1,
    ) -> None:
        user, chat = _ids(update)
        pending = await self._run(
            self.panel.request,
            user_id=user,
            chat_id=chat,
            name=name,
            args=args,
            confirmations=confirmations,
        )
        message = await self._reply(
            update, texts.asked(question, CONFIRM_SECONDS), _confirm_keyboard(pending.token)
        )
        self._spawn(self._expire_later(pending, message, question))

    async def _expire_later(self, pending: Pending, message: Message, question: str) -> None:
        """When the time is up, mark the confirmation expired and say so on its message."""
        delay = (pending.expires_at - self.clock.now()).total_seconds()
        await self.sleep(max(delay, 0.0) + 1.0)
        if await self._run(self.panel.expire_pending, pending.command_id):
            await self._edit(message, texts.expired(question))

    async def on_button(self, update: Update, _context: Context) -> None:
        query = update.callback_query
        if query is None:
            return
        kind, _, rest = (query.data or "").partition(":")
        if kind == "ok":
            await self._on_confirm(update, query, rest)
        elif kind == "no":
            await self._on_cancel(update, query, rest)
        elif kind == "st":
            await self._on_strategy(update, query, rest)
        else:
            await self._answer(query)

    async def _on_confirm(self, update: Update, query: CallbackQuery, token: str) -> None:
        user, chat = _ids(update)
        result = await self._run(self.panel.confirm, token, user)
        message = query.message if isinstance(query.message, Message) else None
        question = _question(message)
        step = result.step
        if step is Step.NOT_YOURS:
            await self._answer(query, texts.not_yours(), alert=True)
            return
        if step in (Step.UNKNOWN, Step.USED):
            # A second tap, or an old copy of the message: its text may already hold
            # the outcome of the first tap, so only the buttons go.
            await self._answer(query, texts.used_short())
            await self._drop_buttons(message)
        elif step is Step.EXPIRED:
            await self._answer(query)
            await self._edit(message, texts.expired(question))
        elif step is Step.SECOND:
            await self._answer(query)
            await self._second(result, message, question)
        elif step is Step.QUEUED:
            if result.command_id is not None:  # first: the outcome must not hang on the edit
                self._spawn(self._follow(result.command_id, chat, message))
            await self._answer(query)
            await self._edit(message, texts.queued(question))
        else:
            await self._answer(query)
            ok = step is Step.DONE
            await self._edit(message, f"{question}\n{texts.outcome(ok, result.text)}")

    async def _second(self, result: Confirmed, message: Message | None, question: str) -> None:
        if result.token is None or result.expires_at is None or result.command_id is None:
            return
        if result.name == CommandName.RESUME.value:
            second = f"{question}\n\n{texts.resume_second()}"
        elif result.name == CommandName.MODE.value:
            second = f"{question}\n\n{texts.mode_live_second()}"
        else:
            second = texts.second_confirm(question)
        if message is not None:
            pending = Pending(result.command_id, result.token, result.expires_at)
            self._spawn(self._expire_later(pending, message, second))
        await self._edit(
            message,
            texts.asked(second, CONFIRM_SECONDS),
            _confirm_keyboard(result.token, second=True),
        )

    async def _on_cancel(self, update: Update, query: CallbackQuery, token: str) -> None:
        user, _ = _ids(update)
        message = query.message if isinstance(query.message, Message) else None
        question = _question(message)
        if await self._run(self.panel.cancel, token, user):
            await self._answer(query)
            await self._edit(message, texts.cancelled(question))
        else:
            await self._answer(query, texts.used_short())
            await self._drop_buttons(message)

    async def _on_strategy(self, update: Update, query: CallbackQuery, data: str) -> None:
        """``st:<1 on | 0 off>:<index>:<digest of the names>``: off at once, on confirmed."""
        rows = await self._run(self.panel.strategies)
        message = query.message if isinstance(query.message, Message) else None
        parts = data.split(":")
        valid = (
            len(parts) == 3
            and parts[0] in ("0", "1")
            and parts[1].isdigit()
            and parts[2] == _names_digest(rows)
            and int(parts[1]) < len(rows)
        )
        if not valid:
            await self._answer(query, texts.strategies_changed())
            await self._edit(message, texts.strategies(rows), _strategy_keyboard(rows))
            return
        on, row = parts[0] == "1", rows[int(parts[1])]
        if on and not row.enabled:
            await self._answer(query)
            question = texts.strategy_on_confirm(row.name)
            await self._ask(update, CommandName.STRATEGY_ON, {"strategy": row.name}, question)
            return
        if not on and row.enabled:
            await self._run(self.panel.switch_off, row.name, _actor(update))
            rows = await self._run(self.panel.strategies)
        await self._answer(query, texts.strategy_switched(row.name, enabled=on))
        await self._edit(message, texts.strategies(rows), _strategy_keyboard(rows))

    # ------------------------------------------------------------------ engine queue

    async def _queue(self, update: Update, name: CommandName, args: dict[str, Any]) -> None:
        user, chat = _ids(update)
        command_id = await self._run(
            self.panel.queue, user_id=user, chat_id=chat, name=name, args=args
        )
        message: Message | None = None
        try:
            message = await self._reply(update, texts.sent_to_engine())
        finally:  # the command is queued: its outcome is sent even if this reply failed
            self._spawn(self._follow(command_id, chat, message))

    async def _follow(self, command_id: int, chat_id: int, message: Message | None) -> None:
        """Wait for the engine's outcome and send it; expire the command if not taken."""
        began = self.monotonic()
        told_slow = False
        while True:
            elapsed = self.monotonic() - began
            fast = elapsed < FOLLOW_FAST_FOR
            await self.sleep(FOLLOW_FAST_SECONDS if fast else FOLLOW_SLOW_SECONDS)
            try:
                state = await self._run(self.panel.state, command_id)
                if state.status is CommandStatus.QUEUED and self.clock.now() >= state.expires_at:
                    if await self._run(self.panel.expire_queued, command_id):
                        await self._send(chat_id, texts.engine_late(), message)
                        return
                    continue  # taken by the engine just now
            except DATABASE_DOWN:
                continue
            if state.status in FINISHED:
                ok = state.status is CommandStatus.DONE
                await self._send(chat_id, texts.outcome(ok, state.text), message)
                return
            if state.status in NOT_RUN:
                await self._send(chat_id, texts.engine_late(), message)
                return
            started = state.started_at
            if (
                state.status is CommandStatus.EXECUTING
                and started is not None
                and self.clock.now() - started >= SLOW_AFTER
                and not told_slow
            ):
                told_slow = True
                await self._send(chat_id, texts.engine_slow(), message)
            if self.monotonic() - began >= FOLLOW_GIVE_UP:
                await self._send(chat_id, texts.follow_lost(), message)
                return

    # ------------------------------------------------------------------ sending

    async def _reply(
        self, update: Update, text: str, markup: InlineKeyboardMarkup | None = None
    ) -> Message:
        """Answer in the chat of ``update``; a long text goes in several messages."""
        target = update.effective_message
        if target is None:
            raise RuntimeError("update without a message")
        pieces = split_text(text)
        for piece in pieces[:-1]:
            await target.reply_text(piece)
        return await target.reply_text(pieces[-1], reply_markup=markup)

    async def _edit(
        self, message: Message | None, text: str, markup: InlineKeyboardMarkup | None = None
    ) -> None:
        """Replace the text of a question; without ``markup`` its buttons go away."""
        if message is None:
            return
        try:
            await message.edit_text(split_text(text)[0], reply_markup=markup)
        except BadRequest as exc:  # not modified, or too old to edit
            log.info("telegram_edit_skipped", error=str(exc)[:200])

    async def _drop_buttons(self, message: Message | None) -> None:
        """Take the buttons off a message and leave its text."""
        if message is None or message.reply_markup is None:
            return
        try:
            await message.edit_reply_markup(reply_markup=None)
        except BadRequest as exc:  # not modified: they were gone already
            log.info("telegram_edit_skipped", error=str(exc)[:200])

    async def _answer(self, query: CallbackQuery, text: str = "", *, alert: bool = False) -> None:
        """Stop the spinner of a tapped button. A failure (a tap answered too late, after
        a restart; the network) must not stop what the tap does: the answer is cosmetic."""
        try:
            await query.answer(text[:190] or None, show_alert=alert)
        except TelegramError as exc:
            log.info("telegram_answer_skipped", error=type(exc).__name__)

    async def _send(self, chat_id: int, text: str, reply_to: Message | None = None) -> None:
        """A message outside a handler (an outcome): retried briefly on network errors."""
        reply = (
            None
            if reply_to is None
            else ReplyParameters(message_id=reply_to.message_id, allow_sending_without_reply=True)
        )
        await self._retrying(
            lambda: self.app.bot.send_message(chat_id, text, reply_parameters=reply)
        )

    async def _send_photo(self, chat_id: int, image: bytes, caption: str) -> None:
        await self._retrying(
            lambda: self.app.bot.send_photo(chat_id, photo=image, caption=caption[:1024])
        )

    async def _retrying(self, call: Callable[[], Awaitable[object]]) -> None:
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                await call()
                return
            except (Forbidden, BadRequest, ChatMigrated) as exc:
                log.warning("telegram_send_refused", error=str(exc)[:200])
                return
            except TelegramError as exc:
                log.warning("telegram_send_failed", attempt=attempt, error=type(exc).__name__)
                if attempt < SEND_ATTEMPTS:
                    await self.sleep(_retry_seconds(exc) or 2.0 * attempt)

    # ================================================================== loops

    async def heartbeat(self) -> None:
        if not await self._run(self.lock.held):
            raise LockLost("lock del bot Telegram perso: un altro processo potrebbe essere attivo")
        await self._run(self.panel.beat, self.started_at, len(self.allowed))

    async def report(self) -> None:
        if self.report_at is None or not await self._run(self.panel.report_due, self.report_at):
            return
        day = await self._run(self.panel.last_24h)
        blocks = await self._run(self.panel.blocks)
        mode, rows = await self._run(self.panel.positions)
        body = texts.daily_report(mode, day, blocks, len(rows), self.quote)
        await self._run(self.panel.queue_report, body)
        log.info("daily_report_queued")

    async def deliver(self) -> None:
        """Send what is waiting in the outbox, grouped; back off on network errors."""
        if self.monotonic() < self._outbox_retry_at:
            return
        items = await self._run(self.panel.outbox)
        if not items:
            return
        urgent = any(item.priority is not Priority.INFO for item in items)
        if not urgent and self.clock.now() - items[0].created_at < GROUP_WINDOW:
            return  # an INFO burst may still be arriving
        for ids, text in pack(items):
            sent = await self._broadcast(text) if text else Sent(Delivery.SENT)
            if sent.delivery is Delivery.RETRY:
                if ids:
                    await self._run(self.panel.not_delivered, ids, sent.error, permanent=False)
                self._outbox_failures += 1
                pause = sent.retry_after or min(2.0**self._outbox_failures, MAX_BACKOFF_SECONDS)
                self._outbox_retry_at = self.monotonic() + pause
                log.warning("outbox_retry", seconds=pause, error=sent.error)
                return
            if ids and sent.delivery is Delivery.REFUSED:
                await self._run(self.panel.not_delivered, ids, sent.error, permanent=True)
            elif ids:
                await self._run(self.panel.delivered, ids)
        self._outbox_failures = 0

    async def _broadcast(self, text: str) -> Sent:
        refused: list[str] = []
        for user in sorted(self.allowed):
            try:
                await self.app.bot.send_message(user, text)
            except (Forbidden, BadRequest, ChatMigrated) as exc:
                # The user blocked the bot or never opened it: retrying does not help.
                log.error("telegram_message_refused", user_id=user, error=str(exc)[:200])
                refused.append(f"{user}: {type(exc).__name__}")
            except TelegramError as exc:
                return Sent(Delivery.RETRY, type(exc).__name__, _retry_seconds(exc))
        if refused and len(refused) == len(self.allowed):
            return Sent(Delivery.REFUSED, "; ".join(refused))
        return Sent(Delivery.SENT)


# ====================================================================== helpers


def split_text(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Pieces within Telegram's limit, cut at the end of a line where possible."""
    pieces: list[str] = []
    while _units(text) > limit:
        end = _fit(text, limit)
        cut = text.rfind("\n", 0, end)
        if cut <= 0:
            cut = end
        pieces.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text or not pieces:
        pieces.append(text)
    return pieces


def pack(items: Sequence[OutboxItem], limit: int = MESSAGE_LIMIT) -> list[tuple[list[int], str]]:
    """The outbox as messages: bodies joined by a blank line, each message within the limit.

    Each message carries the ids it completes; the pieces of a body too long for one
    message carry its id on the last piece.
    """
    batches: list[tuple[list[int], str]] = []
    ids: list[int] = []
    text = ""
    for item in items:
        body = item.body.strip()
        joined = f"{text}\n\n{body}" if text and body else text or body
        if _units(joined) <= limit:
            ids.append(item.id)
            text = joined
            continue
        if ids:
            batches.append((ids, text))
        pieces = split_text(body, limit)
        batches.extend(([], piece) for piece in pieces[:-1])
        ids, text = [item.id], pieces[-1]
    if ids:
        batches.append((ids, text))
    return batches


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _fit(text: str, limit: int) -> int:
    """The longest prefix of ``text`` within ``limit`` UTF-16 code units."""
    units = 0
    for index, char in enumerate(text):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > limit:
            return index
    return len(text)


def _retry_seconds(exc: TelegramError) -> float | None:
    if not isinstance(exc, RetryAfter):
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        value: Any = exc.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


def _command(text: str) -> str:
    return text.split()[0].lstrip("/").split("@")[0].lower() if text.strip() else ""


def _ids(update: Update) -> tuple[int, int]:
    user, chat = update.effective_user, update.effective_chat
    if user is None or chat is None:
        raise RuntimeError("update without user or chat")
    return user.id, chat.id


def _actor(update: Update) -> str:
    user, _ = _ids(update)
    return f"telegram:{user}"


def _question(message: Message | None) -> str:
    """The question of a confirmation message, without the line about the deadline."""
    text = message.text if message is not None and message.text else ""
    head, separator, _ = text.rpartition("\nConferma entro")
    return head if separator else text


def _confirm_keyboard(token: str, *, second: bool = False) -> InlineKeyboardMarkup:
    label = texts.second_label() if second else texts.confirm_label()
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(label, callback_data=f"ok:{token}"),
                InlineKeyboardButton(texts.cancel_label(), callback_data=f"no:{token}"),
            ]
        ]
    )


def _names_digest(rows: Sequence[StrategyView]) -> str:
    joined = "\n".join(row.name for row in rows)
    return hashlib.sha256(joined.encode()).hexdigest()[:8]


def _strategy_keyboard(rows: Sequence[StrategyView]) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    digest = _names_digest(rows)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"{'🟢' if row.enabled else '⚪️'} {row.name}: "
                    f"{'spegni' if row.enabled else 'accendi'}",
                    callback_data=f"st:{0 if row.enabled else 1}:{index}:{digest}",
                )
            ]
            for index, row in enumerate(rows)
        ]
    )
