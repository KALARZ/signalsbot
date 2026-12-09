"""Telegram in memory, for the bot's tests: the Bot API, updates from the user, virtual time.

``FakeTelegram`` stands in for the HTTP layer of python-telegram-bot: every call the bot
makes is recorded and answered as Telegram would, or fails as asked. ``Harness`` builds
the real ``ControlBot`` on top of it, feeds it updates and lets virtual time pass for
the tasks it starts (confirmations that expire, engine outcomes it waits for).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application
from telegram.request import BaseRequest, RequestData

from ksb.core.enums import Mode
from ksb.runtime.locks import LocalLock
from ksb.telegram_bot.actions import Panel
from ksb.telegram_bot.backtests import Outcome
from ksb.telegram_bot.bot import ControlBot
from tests.support.clock import FakeClock
from tests.support.world import World

USER = 4242
OTHER_USER = 5151
STRANGER = 6666
BOT_USER = {"id": 999, "is_bot": True, "first_name": "KSB", "username": "ksb_test_bot"}
TOKEN = "123456:TEST-TOKEN-NOT-REAL"
NOT_MODIFIED = (
    "Bad Request: message is not modified: specified new message content and reply markup "
    "are exactly the same as a current content and reply markup of the message"
)


@dataclass
class Call:
    method: str
    params: dict[str, Any]


class FakeTelegram(BaseRequest):
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: list[Call] = []
        self.messages: dict[int, dict[str, Any]] = {}  # the bot's messages, as last edited
        self.photos: list[tuple[str, bytes]] = []  # caption and image of each photo sent
        self.history: list[dict[str, Any]] = []  # every version: a phone may show an old one
        self.updates: list[dict[str, Any]] = []  # what the next getUpdates returns
        self._failures: list[tuple[str, Exception | tuple[int, dict[str, Any]]]] = []
        self._ids = itertools.count(1000)

    # ------------------------------------------------------------------ BaseRequest

    @property
    def read_timeout(self) -> float | None:
        return 5.0

    async def initialize(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        read_timeout: Any = None,
        write_timeout: Any = None,
        connect_timeout: Any = None,
        pool_timeout: Any = None,
    ) -> tuple[int, bytes]:
        name = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data is not None else {}
        if name == "sendPhoto" and request_data is not None and request_data.multipart_data:
            [(_, image, _)] = request_data.multipart_data.values()
            self.photos.append((str(params.get("caption", "")), bytes(image)))
        if name == "getUpdates" and not self.updates:
            await asyncio.sleep(0.01)  # long polling: nothing new for a moment
        for index, (failing, failure) in enumerate(self._failures):
            if failing == name:
                del self._failures[index]
                if isinstance(failure, Exception):
                    raise failure
                status, payload = failure
                return status, json.dumps(payload).encode()
        if self._unchanged(name, params):
            payload = {"ok": False, "error_code": 400, "description": NOT_MODIFIED}
            return 400, json.dumps(payload).encode()
        self.calls.append(Call(name, params))
        return 200, json.dumps({"ok": True, "result": self._result(name, params)}).encode()

    # ------------------------------------------------------------------ test controls

    def fail(self, method: str, error: TelegramError | int, description: str = "") -> None:
        """The next call of ``method`` fails: a network error, or an error answer."""
        if isinstance(error, int):
            payload: dict[str, Any] = {"ok": False, "error_code": error, "description": description}
            if error == 429:
                payload["parameters"] = {"retry_after": 7}
            self._failures.append((method, (error, payload)))
        else:
            self._failures.append((method, error))

    def sent(self, chat_id: int | None = None) -> list[str]:
        return [
            str(c.params["text"])
            for c in self.calls
            if c.method == "sendMessage" and (chat_id is None or c.params["chat_id"] == chat_id)
        ]

    def edits(self) -> list[str]:
        return [str(c.params["text"]) for c in self.calls if c.method == "editMessageText"]

    def answers(self) -> list[str]:
        return [
            str(c.params.get("text", "")) for c in self.calls if c.method == "answerCallbackQuery"
        ]

    def said(self, start: int = 0) -> list[str]:
        """What the user could read, from call ``start``: messages, edits, button alerts."""
        visible = ("sendMessage", "editMessageText", "answerCallbackQuery")
        return [
            str(c.params["text"])
            for c in self.calls[start:]
            if c.method in visible and c.params.get("text")
        ]

    def reset(self) -> None:
        self.calls.clear()

    def last_message(self) -> dict[str, Any]:
        return self.messages[max(self.messages)]

    def buttons(self, message: dict[str, Any] | None = None) -> list[tuple[str, str]]:
        """(label, data) of the buttons on a message (the last one by default)."""
        target = message if message is not None else self.last_message()
        rows = (target.get("reply_markup") or {}).get("inline_keyboard", [])
        return [(b["text"], b["callback_data"]) for row in rows for b in row]

    def message_with(self, data: str) -> dict[str, Any]:
        """The message showing the button ``data``: as it is now, else an older version
        (a tap on a phone that still shows the buttons)."""
        candidates = [self.messages[i] for i in sorted(self.messages, reverse=True)]
        for message in [*candidates, *reversed(self.history)]:
            if any(d == data for _, d in self.buttons(message)):
                return message
        raise AssertionError(f"no message with the button {data}")

    # ------------------------------------------------------------------ answers

    def _unchanged(self, name: str, params: dict[str, Any]) -> bool:
        """An edit that changes nothing: Telegram refuses it."""
        if name not in ("editMessageText", "editMessageReplyMarkup"):
            return False
        current = self.messages.get(int(params["message_id"]))
        if current is None:
            return False
        text = params["text"] if name == "editMessageText" else current["text"]
        return bool(
            text == current["text"] and params.get("reply_markup") == current.get("reply_markup")
        )

    def _result(self, name: str, params: dict[str, Any]) -> Any:
        if name == "getMe":
            return BOT_USER
        if name == "sendMessage":
            message = self._message(int(params["chat_id"]), next(self._ids), params)
            self.messages[message["message_id"]] = message
            self.history.append(message)
            return message
        if name == "editMessageText":
            message_id = int(params["message_id"])
            message = self._message(int(params["chat_id"]), message_id, params)
            self.messages[message_id] = message
            self.history.append(message)
            return message
        if name == "editMessageReplyMarkup":
            message_id = int(params["message_id"])
            message = {k: v for k, v in self.messages[message_id].items() if k != "reply_markup"}
            if params.get("reply_markup"):
                message["reply_markup"] = params["reply_markup"]
            self.messages[message_id] = message
            self.history.append(message)
            return message
        if name == "sendPhoto":
            message = self._message(int(params["chat_id"]), next(self._ids), {"text": ""})
            del message["text"]
            photo = {"file_id": "p", "file_unique_id": "p", "width": 800, "height": 500}
            message.update(photo=[photo], caption=params.get("caption", ""))
            return message
        if name == "getUpdates":
            updates, self.updates = self.updates, []
            return updates
        return True  # answerCallbackQuery, deleteWebhook, ...

    def _message(self, chat_id: int, message_id: int, params: dict[str, Any]) -> dict[str, Any]:
        message: dict[str, Any] = {
            "message_id": message_id,
            "date": int(self.clock.now().timestamp()),
            "chat": {"id": chat_id, "type": "private", "first_name": "K"},
            "from": BOT_USER,
            "text": params["text"],
        }
        if params.get("reply_markup"):
            message["reply_markup"] = params["reply_markup"]
        return message


class VirtualTime:
    """``sleep`` for the bot's tasks: they wake when the test moves the clock past them."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sleepers: list[tuple[datetime, asyncio.Future[None]]] = []

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.sleepers.append((self.clock.now() + timedelta(seconds=seconds), future))
        await future

    async def settle(self, tasks: set[asyncio.Task[None]]) -> None:
        """Wait until every task is finished or asleep (their database calls run in threads)."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            live = [task for task in tasks if not task.done()]
            asleep = sum(1 for _, future in self.sleepers if not future.done())
            if asleep >= len(live):
                return
            await asyncio.sleep(0.002)
        raise AssertionError("the bot's tasks did not settle")

    async def advance(self, seconds: float, tasks: set[asyncio.Task[None]]) -> None:
        end = self.clock.now() + timedelta(seconds=seconds)
        while True:
            await self.settle(tasks)
            due = [item for item in self.sleepers if item[0] <= end and not item[1].done()]
            if not due:
                break
            wake = min(at for at, _ in due)
            self.clock.current = max(self.clock.current, wake)
            for item in list(self.sleepers):
                if item[0] <= self.clock.now():
                    self.sleepers.remove(item)
                    if not item[1].done():
                        item[1].set_result(None)
        self.clock.current = max(self.clock.current, end)
        self.sleepers = [item for item in self.sleepers if not item[1].done()]
        await self.settle(tasks)


class FakeBacktests:
    """``ksb backtest`` as the bot sees it: an outcome after ``seconds`` of virtual time."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.outcome = Outcome(ok=True, text="Backtest trend [4h]\nROI +12,3%", chart=b"PNG")
        self.seconds = 0.0
        self.sleep: Callable[[float], Awaitable[None]] | None = None

    async def run(self, strategy: str, symbol: str, timeframe: str, period: str) -> Outcome:
        self.calls.append([strategy, symbol, timeframe, period])
        if self.seconds and self.sleep is not None:
            await self.sleep(self.seconds)
        return self.outcome


class FakePrices:
    def __init__(self, world: World) -> None:
        self.world = world
        self.calls = 0
        self.broken = False

    def bids(self, mode: Mode, symbols: Any) -> dict[str, Decimal]:
        self.calls += 1
        if self.broken:
            raise RuntimeError("prices down")
        return {s: self.world.exchange.fetch_quote(s).bid for s in symbols}


@dataclass
class Harness:
    world: World
    telegram: FakeTelegram
    polling: FakeTelegram  # the connection that polls for updates
    bot: ControlBot
    prices: FakePrices
    backtests: FakeBacktests
    time: VirtualTime
    monotonic: list[float] = field(default_factory=lambda: [1000.0])
    _updates: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    @classmethod
    def build(cls, world: World, allowed: list[int] | None = None) -> Harness:
        settings = world.settings.model_copy(
            update={
                "telegram": world.settings.telegram.model_copy(
                    update={"allowed_user_ids": allowed or [USER]}
                )
            }
        )
        telegram = FakeTelegram(world.clock)
        polling = FakeTelegram(world.clock)
        application = (
            Application.builder()
            .token(TOKEN)
            .request(telegram)
            .get_updates_request(polling)
            .build()
        )
        prices = FakePrices(world)
        backtests = FakeBacktests()
        monotonic = [1000.0]
        bot = ControlBot(
            application=application,
            panel=Panel(db=world.db, settings=settings, clock=world.clock),
            settings=settings,
            prices=prices,
            backtester=backtests,
            clock=world.clock,
            lock=LocalLock(f"telegram-test-{id(telegram)}"),
            monotonic=lambda: monotonic[0],
        )
        virtual = VirtualTime(world.clock)
        bot.sleep = virtual.sleep
        backtests.sleep = virtual.sleep
        return cls(world, telegram, polling, bot, prices, backtests, virtual, monotonic)

    async def start(self) -> None:
        await self.bot.app.initialize()
        self.telegram.reset()

    async def stop(self) -> None:
        for task in list(self.bot._tasks):
            task.cancel()
        await asyncio.gather(*self.bot._tasks, return_exceptions=True)
        await self.bot.app.shutdown()

    # ------------------------------------------------------------------ the user

    def message(self, text: str, *, user: int = USER, age: float = 0) -> dict[str, Any]:
        """The update Telegram sends when the user writes ``text`` in the private chat."""
        message: dict[str, Any] = {
            "message_id": next(self._updates),
            "date": int((self.world.clock.now() - timedelta(seconds=age)).timestamp()),
            "chat": {"id": user, "type": "private", "first_name": "K"},
            "from": {"id": user, "is_bot": False, "first_name": "K"},
            "text": text,
        }
        if text.startswith("/"):
            message["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
            ]
        return {"update_id": next(self._updates), "message": message}

    async def send(
        self,
        text: str,
        *,
        user: int = USER,
        chat_type: str = "private",
        chat_id: int | None = None,
        age: float = 0,
    ) -> list[str]:
        """The user writes ``text``. Returns what the bot said back."""
        before = len(self.telegram.calls)
        message: dict[str, Any] = {
            "message_id": next(self._updates),
            "date": int((self.world.clock.now() - timedelta(seconds=age)).timestamp()),
            "chat": {"id": chat_id or user, "type": chat_type, "first_name": "K"},
            "from": {"id": user, "is_bot": False, "first_name": "K"},
            "text": text,
        }
        if text.startswith("/"):
            message["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
            ]
        await self._process({"update_id": next(self._updates), "message": message})
        return self._said_since(before)

    async def tap(self, data: str, *, user: int = USER) -> list[str]:
        """The user taps the button carrying ``data``. Returns what the bot said."""
        before = len(self.telegram.calls)
        message = self.telegram.message_with(data)
        query = {
            "id": str(next(self._updates)),
            "from": {"id": user, "is_bot": False, "first_name": "K"},
            "chat_instance": "test",
            "data": data,
            "message": message,
        }
        await self._process({"update_id": next(self._updates), "callback_query": query})
        return self._said_since(before)

    async def advance(self, seconds: float) -> list[str]:
        """Let ``seconds`` of virtual time pass. Returns what the bot said meanwhile."""
        before = len(self.telegram.calls)
        self.monotonic[0] += seconds
        await self.time.advance(seconds, self.bot._tasks)
        return self._said_since(before)

    async def settle(self) -> list[str]:
        before = len(self.telegram.calls)
        await self.time.settle(self.bot._tasks)
        return self._said_since(before)

    def button(self, label_part: str) -> str:
        """The data of the newest button whose label contains ``label_part``."""
        for message_id in sorted(self.telegram.messages, reverse=True):
            for label, data in self.telegram.buttons(self.telegram.messages[message_id]):
                if label_part in label:
                    return data
        raise AssertionError(f"no button {label_part!r} on the messages")

    async def _process(self, data: dict[str, Any]) -> None:
        update = Update.de_json(data, self.bot.app.bot)
        await self.bot.app.process_update(update)
        await self.time.settle(self.bot._tasks)

    def _said_since(self, index: int) -> list[str]:
        return self.telegram.said(index)
