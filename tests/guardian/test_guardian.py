"""Guardian: kill switch, block enforcement and watchdog, on both databases."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ksb.config.settings import TelegramSettings
from ksb.core.enums import (
    Mode,
    NotificationStatus,
    OrderRole,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    PositionStatus,
    Priority,
)
from ksb.core.ids import client_order_id
from ksb.db.models import EquitySnapshot, Heartbeat, Notification, Position
from ksb.db.session import system_state
from ksb.execution.adapters.base import (
    ExchangeUnavailable,
    OrderNotFound,
    OrderSnapshot,
    Quote,
)
from ksb.guardian.service import Guardian, GuardianVenue, TelegramDirect
from ksb.observability import messages
from ksb.observability.heartbeat import beat
from ksb.runtime.errors import LockLost, ModeChanged
from tests.support.factories import BTC
from tests.support.world import MODE, World


class Phone:
    """Telegram as the guardian sees it: messages delivered, or not."""

    def __init__(self, *, works: bool = True) -> None:
        self.works = works
        self.messages: list[str] = []

    def send(self, text: str) -> bool:
        if self.works:
            self.messages.append(text)
        return self.works


class Venue:
    """The simulated exchange, plus orders resting on the book: the simulator settles
    every limit buy at once, as the v1 IOC entries are."""

    def __init__(self, world: World) -> None:
        self.inner = world.adapter
        self.clock = world.clock
        self.resting: dict[str, OrderSnapshot] = {}

    def rest(self, client: str, symbol: str = BTC) -> str:
        self.resting[client] = OrderSnapshot(
            client_order_id=client,
            exchange_order_id=f"x-{len(self.resting)}",
            symbol=symbol,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            status=OrderStatus.OPEN,
            quantity=Decimal("0.01"),
            filled_quantity=Decimal(0),
            cumulative_quote=Decimal(0),
            price=Decimal("80000"),
            stop_price=None,
            list_client_order_id=None,
            exchange_list_id=None,
            ts=self.clock.now(),
        )
        return client

    def entry(self, mode: Mode = MODE) -> str:
        return self.rest(client_order_id(mode, OrderRole.ENTRY))

    def status(self, client: str) -> OrderStatus:
        return self.resting[client].status

    def fetch_quote(self, symbol: str) -> Quote:
        return self.inner.fetch_quote(symbol)

    def fetch_open_orders(self, symbol: str | None = None) -> list[OrderSnapshot]:
        resting = [o for o in self.resting.values() if o.status is OrderStatus.OPEN]
        return [*self.inner.fetch_open_orders(symbol), *resting]

    def cancel_order(self, symbol: str, client: str) -> OrderSnapshot:
        if client not in self.resting:
            return self.inner.cancel_order(symbol, client)
        if self.resting[client].status is not OrderStatus.OPEN:
            raise OrderNotFound(client)
        self.resting[client] = replace(self.resting[client], status=OrderStatus.CANCELED)
        return self.resting[client]


class FakeLock:
    def __init__(self) -> None:
        self.is_held = True

    def acquire(self) -> bool:
        self.is_held = True
        return True

    def held(self) -> bool:
        return self.is_held

    def release(self) -> None:
        self.is_held = False


def _guardian(world: World, phone: Phone | None = None, venue: Venue | None = None) -> Guardian:
    return Guardian(
        db=world.db,
        settings=world.settings,
        mode=MODE,
        venue_name=world.engine.venue,
        venue=venue or Venue(world),
        alerts=phone or Phone(),
        lock=FakeLock(),
        clock=world.clock,
    )


def _pass(world: World, guardian: Guardian, seconds: float = 30) -> None:
    world.clock.advance(seconds)
    guardian.tick()


def _engine_alive(world: World) -> None:
    with world.db.transaction() as s:
        now = world.clock.now()
        beat(s, "engine", status="running", started_at=now, now=now)


def _outbox(world: World) -> list[tuple[Priority, NotificationStatus, str]]:
    with world.db.transaction() as s:
        rows = s.query(Notification).order_by(Notification.id).all()
        return [(n.priority, n.status, n.body) for n in rows]


def _open_ids(world: World) -> list[str]:
    return world.active_on_exchange(BTC)


# ---------------------------------------------------------------------- kill switch


def test_a_loss_limit_blocks_entries_cancels_pending_ones_and_alarms(world: World) -> None:
    position_id = world.open_position()  # its stop stays where it is
    [stop] = [o.client_order_id for o in world.orders(position_id, OrderRole.STOP_LOSS)]
    venue = Venue(world)
    entry = venue.entry()
    mine = venue.rest("web_8f3a2c")  # placed by hand in the app
    world.add_snapshot(ago=timedelta(hours=25), equity="10400")
    _engine_alive(world)
    phone = Phone()

    _guardian(world, phone, venue).tick()

    with world.db.transaction() as s:
        state = system_state(s)
        assert (state.halt_reason, state.updated_by) == ("daily", "guardian")
    assert venue.status(entry) is OrderStatus.CANCELED
    assert venue.status(mine) is OrderStatus.OPEN
    assert stop in _open_ids(world)
    [message] = phone.messages
    assert "KILL SWITCH (perdita su 24 ore" in message
    assert (Priority.CRITICAL, NotificationStatus.SENT, message) in _outbox(world)


def test_a_halt_ends_after_24_hours_and_does_not_start_again_for_the_same_loss(
    world: World,
) -> None:
    guardian = _guardian(world)
    _engine_alive(world)
    guardian.tick()  # first snapshot: 10000
    world.clock.advance(60)
    with world.db.transaction() as s:  # a loss of 400 (4%), between two snapshots
        s.add(
            Position(
                mode=MODE,
                venue=world.engine.venue,
                strategy="trend",
                symbol=BTC,
                side=PositionSide.LONG,
                status=PositionStatus.CLOSED,
                realized_pnl=Decimal("-400"),
                closed_at=world.clock.now(),
            )
        )
    _engine_alive(world)
    guardian.tick()
    with world.db.transaction() as s:
        until = system_state(s).halted_until
    assert until is not None

    world.clock.advance(24 * 3600 + 30)
    _engine_alive(world)
    guardian.tick()

    with world.db.transaction() as s:
        state = system_state(s)
        assert state.halted_until == until  # not started again
        assert state.entries_allowed(world.clock.now())


def test_a_drawdown_locks_the_bot(world: World) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="12000")
    _engine_alive(world)
    phone = Phone()

    _guardian(world, phone).tick()

    with world.db.transaction() as s:
        assert system_state(s).locked
    assert "sblocco solo manuale" in phone.messages[0]


def test_flat_within_half_a_trade_of_the_drawdown_floor_the_bot_locks(world: World) -> None:
    # Peak 11 740: the floor is 9 979, 21 below the equity, less than half the 100 of a trade.
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="11740")
    _engine_alive(world)
    phone = Phone()

    _guardian(world, phone).tick()

    with world.db.transaction() as s:
        state = system_state(s)
        assert state.locked
        assert state.lock_reason == "drawdown 14,82%, a meno di mezzo trade dal limite"
    [message] = phone.messages
    assert "KILL SWITCH (drawdown a meno di mezzo trade dal limite, -14,82%)" in message
    assert "sblocco solo manuale" in message


@pytest.mark.parametrize("held", ["filled", "in flight"])
def test_near_the_drawdown_floor_a_position_held_can_still_recover(world: World, held: str) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="11740")
    if held == "filled":
        world.open_position()
    else:
        world.prepare_entry()  # entry order sent, nothing filled yet
    _engine_alive(world)

    _guardian(world).tick()

    with world.db.transaction() as s:
        assert not system_state(s).locked


def test_more_than_half_a_trade_above_the_drawdown_floor_the_bot_keeps_trading(
    world: World,
) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="11650")  # 97.50 above
    _engine_alive(world)

    _guardian(world).tick()

    with world.db.transaction() as s:
        assert not system_state(s).locked


def test_an_alarm_not_delivered_waits_in_the_outbox(world: World) -> None:
    world.add_snapshot(ago=timedelta(hours=25), equity="10400")
    _engine_alive(world)

    _guardian(world, Phone(works=False)).tick()

    [(priority, status, body)] = _outbox(world)
    assert (priority, status) == (Priority.CRITICAL, NotificationStatus.PENDING)
    assert "KILL SWITCH" in body


def test_a_pause_is_enforced_even_if_the_engine_is_stuck(world: World) -> None:
    venue = Venue(world)
    entry = venue.entry()
    with world.db.transaction() as s:
        system_state(s).paused = True
    _engine_alive(world)

    _guardian(world, venue=venue).tick()

    assert venue.status(entry) is OrderStatus.CANCELED


def test_entries_are_left_to_the_engine_while_they_are_allowed(world: World) -> None:
    venue = Venue(world)
    entry = venue.entry()
    other_mode = venue.entry(Mode.TESTNET)
    _engine_alive(world)
    guardian = _guardian(world, venue=venue)

    guardian.tick()
    assert venue.status(entry) is OrderStatus.OPEN
    with world.db.transaction() as s:
        system_state(s).paused = True
    _pass(world, guardian)

    assert venue.status(entry) is OrderStatus.CANCELED  # only once paused
    assert venue.status(other_mode) is OrderStatus.OPEN  # not this mode's


def test_the_guardian_cannot_place_orders(world: World) -> None:
    for name in ("place_order", "place_oco"):
        assert not hasattr(GuardianVenue, name)


def test_snapshots_every_five_minutes(world: World) -> None:
    _engine_alive(world)
    guardian = _guardian(world)

    guardian.tick()
    for _ in range(20):
        _engine_alive(world)
        _pass(world, guardian)

    with world.db.transaction() as s:
        sources = [row.source for row in s.query(EquitySnapshot).all()]
    assert sources == ["guardian", "guardian", "guardian"]  # at 0, 300 and 600 s


# ---------------------------------------------------------------------- watchdog


def test_a_silent_engine_is_reported_once_and_so_is_its_return(world: World) -> None:
    phone = Phone()
    guardian = _guardian(world, phone)

    guardian.tick()
    _pass(world, guardian, 90)
    assert phone.messages == []  # never seen: two minutes from the guardian's start
    _pass(world, guardian, 30)
    _pass(world, guardian, 30)
    assert phone.messages == [messages.engine_silent(MODE, 120)]

    _engine_alive(world)
    _pass(world, guardian, 1)

    assert phone.messages == [messages.engine_silent(MODE, 120), messages.engine_back(MODE)]


def test_a_silent_telegram_bot_is_reported_directly_once_the_bot_is_configured(
    world: World,
) -> None:
    settings = world.settings.model_copy(
        update={"telegram": TelegramSettings(allowed_user_ids=[4242])}
    )
    phone = Phone()
    guardian = Guardian(
        db=world.db,
        settings=settings,
        mode=MODE,
        venue_name=world.engine.venue,
        venue=Venue(world),
        alerts=phone,
        lock=FakeLock(),
        clock=world.clock,
    )

    guardian.tick()
    for _ in range(4):
        _engine_alive(world)
        _pass(world, guardian, 30)
    assert phone.messages == [messages.bot_silent(MODE, 120)]  # never seen since our start

    with world.db.transaction() as s:
        now = world.clock.now()
        beat(s, "telegram", status="running", started_at=now, now=now)
    _engine_alive(world)
    _pass(world, guardian, 10)

    assert phone.messages == [messages.bot_silent(MODE, 120), messages.bot_back(MODE)]
    assert [status for _, status, _ in _outbox(world)] == [NotificationStatus.SENT] * 2


def test_database_down_for_two_minutes_alarms_directly_and_cancels_entries(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    venue = Venue(world)
    entry = venue.entry()
    _engine_alive(world)
    phone = Phone()
    guardian = _guardian(world, phone, venue)
    guardian.tick()

    @contextmanager
    def down() -> Iterator[Session]:
        raise OperationalError("SELECT 1", None, Exception("connection refused"))
        yield  # pragma: no cover

    original = world.db.transaction
    monkeypatch.setattr(world.db, "transaction", down)
    _pass(world, guardian)
    _pass(world, guardian, 60)
    assert phone.messages == []
    assert venue.status(entry) is OrderStatus.OPEN

    _pass(world, guardian, 60)  # 120 s without an answer

    assert venue.status(entry) is OrderStatus.CANCELED
    assert phone.messages == [messages.database_down(MODE, 120)]
    _pass(world, guardian)
    assert len(phone.messages) == 1

    monkeypatch.setattr(world.db, "transaction", original)
    _engine_alive(world)
    _pass(world, guardian, 1)
    assert phone.messages[-1] == messages.database_back(MODE, 151)


def test_positions_that_cannot_be_valued_for_two_minutes_are_reported(world: World) -> None:
    world.open_position()
    world.exchange.fail_next("quote", ExchangeUnavailable("timeout"), times=100)
    phone = Phone()
    guardian = _guardian(world, phone)

    guardian.tick()
    for _ in range(5):
        _engine_alive(world)
        _pass(world, guardian)

    assert phone.messages == [messages.guardian_blind(MODE, 120)]


def test_a_fault_in_the_loss_check_does_not_stop_the_block(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    venue = Venue(world)
    entry = venue.entry()
    with world.db.transaction() as s:
        system_state(s).paused = True
    _engine_alive(world)
    phone = Phone()
    guardian = _guardian(world, phone, venue)

    def broken(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("bug")

    monkeypatch.setattr(guardian, "_check_losses", broken)
    guardian.tick()

    assert venue.status(entry) is OrderStatus.CANCELED
    assert phone.messages == [messages.guardian_error(MODE)]


def test_a_changed_mode_or_a_lost_lock_stops_the_guardian(world: World) -> None:
    guardian = _guardian(world)
    with world.db.transaction() as s:
        system_state(s).mode = Mode.TESTNET
    with pytest.raises(ModeChanged):
        guardian.tick()

    guardian.lock.release()
    with pytest.raises(LockLost):
        guardian.tick()


def _guardian_status(world: World) -> tuple[str, dict[str, Any]]:
    with world.db.transaction() as s:
        row = s.get(Heartbeat, "guardian")
        assert row is not None
        return row.status, row.details


def test_a_guardian_that_stops_says_so_and_releases_its_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    guardian = _guardian(world)
    tick = guardian.tick

    def last_pass() -> None:
        tick()
        assert _guardian_status(world)[0] == "running"
        guardian.stop()

    monkeypatch.setattr(guardian, "tick", last_pass)
    guardian.run()

    assert _guardian_status(world)[0] == "stopped"
    assert not guardian.lock.held()


def test_a_guardian_that_lost_its_lock_leaves_the_heartbeat_to_the_new_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = world.clock.now()
    with world.db.transaction() as s:  # written by the guardian that holds the lock now
        beat(s, "guardian", status="running", started_at=now, now=now, details={"new": True})
    guardian = _guardian(world)
    tick = guardian.tick

    def lost() -> None:
        guardian.lock.release()  # the database restarted, and the lock went with it
        tick()

    monkeypatch.setattr(guardian, "tick", lost)
    with pytest.raises(LockLost):
        guardian.run()

    assert _guardian_status(world) == ("running", {"new": True})


def test_a_guardian_stops_even_if_its_last_heartbeat_cannot_be_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    guardian = _guardian(world)
    tick = guardian.tick

    @contextmanager
    def down() -> Iterator[Session]:
        raise OperationalError("SELECT 1", None, Exception("connection refused"))
        yield  # pragma: no cover

    def last_pass() -> None:
        tick()
        monkeypatch.setattr(world.db, "transaction", down)
        guardian.stop()

    monkeypatch.setattr(guardian, "tick", last_pass)
    guardian.run()

    assert not guardian.lock.held()


# ---------------------------------------------------------------------- direct Telegram


def test_direct_telegram_reaches_every_allowed_user() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sender = TelegramDirect(SecretStr("123:abc"), [11, 22], client=client)

    assert sender.send("ciao")
    assert [body["chat_id"] for _, body in seen] == [11, 22]
    assert seen[0] == ("/bot123:abc/sendMessage", {"chat_id": 11, "text": "ciao"})


def test_direct_telegram_failures_never_log_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sender = TelegramDirect(SecretStr("123:abc"), [11], client=client)

    assert not sender.send("ciao")
    assert not TelegramDirect(None, [11], client=client).send("ciao")
    assert "123:abc" not in capsys.readouterr().out
