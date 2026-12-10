"""The bot's own work: the outbox to the phone, the daily report, the heartbeat, its lifecycle."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from telegram.error import NetworkError

from ksb.config.settings import TelegramSettings
from ksb.core.enums import NotificationStatus, Priority
from ksb.db.models import Heartbeat, Notification
from ksb.db.session import system_state
from ksb.observability.audit import notify
from ksb.runtime.errors import LockLost
from ksb.telegram_bot import bot as bot_module
from ksb.telegram_bot.actions import DAILY_REPORT_KIND, OutboxItem
from ksb.telegram_bot.bot import pack, split_text
from tests.support.fake_telegram import OTHER_USER, USER, Harness
from tests.support.world import World

Scenario = Callable[[Harness], Awaitable[None]]


def run(world: World, scenario: Scenario, *, allowed: list[int] | None = None) -> None:
    harness = Harness.build(world, allowed)

    async def main() -> None:
        await harness.start()
        try:
            await scenario(harness)
        finally:
            await harness.stop()

    asyncio.run(main())


def note(world: World, body: str, priority: Priority = Priority.INFO) -> None:
    with world.db.transaction() as s:
        notify(s, priority=priority, kind="test", body=body, now=world.clock.now())


def outbox(world: World) -> list[tuple[str, NotificationStatus, int]]:
    with world.db.transaction() as s:
        rows = s.scalars(select(Notification).order_by(Notification.id))
        return [(n.body, n.status, n.attempts) for n in rows]


# ====================================================================== outbox


def test_info_waits_for_company_and_a_warning_leaves_at_once(world: World) -> None:
    async def scenario(h: Harness) -> None:
        note(world, "📩 Segnale")
        await h.bot.deliver()
        world.clock.advance(3)
        note(world, "✅ Ingresso")
        await h.bot.deliver()
        assert h.telegram.sent() == []  # five seconds for the burst to arrive

        world.clock.advance(2.5)
        await h.bot.deliver()
        assert h.telegram.sent() == ["📩 Segnale\n\n✅ Ingresso"]

        note(world, "Chiusa BTC/USDC")
        note(world, "🛑 KILL SWITCH", Priority.CRITICAL)
        await h.bot.deliver()
        assert h.telegram.sent()[-1] == "Chiusa BTC/USDC\n\n🛑 KILL SWITCH"
        assert {status for _, status, _ in outbox(world)} == {NotificationStatus.SENT}
        assert h.telegram.sent(USER) == h.telegram.sent()

    run(world, scenario)


def test_network_errors_are_retried_after_a_growing_pause(world: World) -> None:
    async def scenario(h: Harness) -> None:
        note(world, "⚠️ allarme", Priority.WARNING)
        h.telegram.fail("sendMessage", NetworkError("connection reset"))
        h.telegram.fail("sendMessage", NetworkError("connection reset"))

        await h.bot.deliver()
        assert outbox(world) == [("⚠️ allarme", NotificationStatus.PENDING, 1)]
        h.monotonic[0] += 1.9
        await h.bot.deliver()  # 2 seconds after the first failure
        assert outbox(world)[0][2] == 1
        h.monotonic[0] += 0.2
        await h.bot.deliver()  # fails again: now 4 seconds
        h.monotonic[0] += 3.9
        await h.bot.deliver()
        assert h.telegram.sent() == []
        h.monotonic[0] += 0.2
        await h.bot.deliver()
        assert h.telegram.sent() == ["⚠️ allarme"]
        assert outbox(world) == [("⚠️ allarme", NotificationStatus.SENT, 3)]

    run(world, scenario)


@pytest.mark.filterwarnings("ignore::telegram.warnings.PTBDeprecationWarning")  # in the library
def test_telegram_asking_to_slow_down_is_obeyed(world: World) -> None:
    async def scenario(h: Harness) -> None:
        note(world, "⚠️ allarme", Priority.WARNING)
        h.telegram.fail("sendMessage", 429, "Too Many Requests: retry after 7")
        await h.bot.deliver()
        h.monotonic[0] += 6.5
        await h.bot.deliver()
        assert h.telegram.sent() == []
        h.monotonic[0] += 0.6
        await h.bot.deliver()
        assert h.telegram.sent() == ["⚠️ allarme"]

    run(world, scenario)


def test_a_message_telegram_refuses_is_not_retried(world: World) -> None:
    async def scenario(h: Harness) -> None:
        note(world, "⚠️ allarme", Priority.WARNING)
        h.telegram.fail("sendMessage", 403, "Forbidden: bot was blocked by the user")
        await h.bot.deliver()
        h.monotonic[0] += 600
        await h.bot.deliver()
        assert outbox(world) == [("⚠️ allarme", NotificationStatus.FAILED, 1)]
        with world.db.transaction() as s:
            error = s.scalars(select(Notification.last_error)).one()
        assert error == f"{USER}: Forbidden"

    run(world, scenario)


def test_every_allowed_user_gets_the_notifications(world: World) -> None:
    async def scenario(h: Harness) -> None:
        note(world, "⚠️ uno", Priority.WARNING)
        await h.bot.deliver()
        assert h.telegram.sent(USER) == h.telegram.sent(OTHER_USER) == ["⚠️ uno"]

        note(world, "⚠️ due", Priority.WARNING)
        h.telegram.fail("sendMessage", 403, "Forbidden: bot was blocked by the user")
        await h.bot.deliver()  # one user blocked the bot: the other still gets it
        assert h.telegram.sent(OTHER_USER) == ["⚠️ uno", "⚠️ due"]
        assert outbox(world)[1][1] is NotificationStatus.SENT

    run(world, scenario, allowed=[USER, OTHER_USER])


def test_a_long_notification_is_cut_into_messages_telegram_accepts(world: World) -> None:
    async def scenario(h: Harness) -> None:
        long = "\n".join(f"riga {i} " + "x" * 90 for i in range(80))  # about 7.800 characters
        note(world, long, Priority.WARNING)
        await h.bot.deliver()
        sent = h.telegram.sent()
        assert len(sent) == 2
        assert all(len(text) <= 4096 for text in sent)
        assert "\n".join(sent) == long
        assert outbox(world)[0][1] is NotificationStatus.SENT

    run(world, scenario)


def test_pieces_count_as_telegram_counts() -> None:
    emoji = "🛑" * 3000  # two UTF-16 units each: 6000 units
    pieces = split_text(emoji)
    assert "".join(pieces) == emoji
    assert all(len(p.encode("utf-16-le")) // 2 <= 4096 for p in pieces)
    assert split_text("") == [""]

    items = [OutboxItem(i, Priority.INFO, body, datetime.now(UTC)) for i, body in enumerate("ab")]
    assert pack(items) == [([0, 1], "a\n\nb")]
    big = OutboxItem(9, Priority.INFO, "y" * 5000, datetime.now(UTC))
    assert [(ids, len(text)) for ids, text in pack([items[0], big])] == [
        ([0], 1),
        ([], 4096),
        ([9], 904),
    ]


# ====================================================================== daily report


def test_the_daily_report_is_queued_once_a_day_at_its_time(world: World) -> None:
    def reports() -> list[str]:
        with world.db.transaction() as s:
            query = select(Notification.body).where(Notification.kind == DAILY_REPORT_KIND)
            return list(s.scalars(query.order_by(Notification.id)))

    async def scenario(h: Harness) -> None:
        # The clock starts at 09:00 in Rome: today's 08:00 report is due.
        await h.bot.report()
        await h.bot.report()
        [report] = reports()
        assert report.startswith("PAPER · 📊 Report giornaliero\nUltime 24 ore: nessun trade")
        assert "Posizioni aperte 0" in report
        assert report.endswith("Ingressi: ✅ consentiti")

        world.clock.current = datetime(2026, 12, 4, 6, 59, tzinfo=UTC)  # 07:59 in Rome
        await h.bot.report()
        assert len(reports()) == 1
        world.clock.current = datetime(2026, 12, 4, 7, 0, 30, tzinfo=UTC)
        await h.bot.report()
        assert len(reports()) == 2

    run(world, scenario)


def test_no_daily_report_when_it_is_switched_off(world: World) -> None:
    harness = Harness.build(world)
    harness.bot.report_at = None
    asyncio.run(harness.bot.report())
    with world.db.transaction() as s:
        assert s.scalars(select(Notification)).first() is None


def test_the_report_time_is_validated() -> None:
    assert TelegramSettings(daily_report_time="21:30").daily_report_time == "21:30"
    assert TelegramSettings(daily_report_time=None).daily_report_time is None
    for bad in ("8:00", "24:00", "08:60", "8"):
        with pytest.raises(ValueError):
            TelegramSettings(daily_report_time=bad)


# ====================================================================== process


def test_the_heartbeat_needs_the_lock(world: World) -> None:
    async def scenario(h: Harness) -> None:
        assert h.bot.lock.acquire()
        await h.bot.heartbeat()
        with world.db.transaction() as s:
            row = s.get_one(Heartbeat, "telegram")
            assert (row.status, row.details) == ("running", {"users": 1})
        h.bot.lock.release()
        with pytest.raises(LockLost):
            await h.bot.heartbeat()

    run(world, scenario)


def test_the_process_polls_sends_and_stops_cleanly(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bot_module, "OUTBOX_SECONDS", 0.01)
    monkeypatch.setattr(bot_module, "HEARTBEAT_SECONDS", 0.01)
    harness = Harness.build(world)
    note(world, "⚠️ allarme", Priority.WARNING)

    async def main() -> None:
        task = asyncio.create_task(harness.bot.run())
        harness.polling.updates.append(harness.message("/pause"))
        for _ in range(500):
            await asyncio.sleep(0.01)
            with world.db.transaction() as s:
                paused = system_state(s).paused
            if paused and harness.telegram.sent()[:1] == ["⚠️ allarme"]:
                break
        harness.bot.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(main())
    with world.db.transaction() as s:
        assert system_state(s).paused  # the /pause came through the real polling
        assert s.get_one(Heartbeat, "telegram").status == "stopped"
    assert harness.telegram.sent()[0] == "⚠️ allarme"
    assert any(t.startswith("⏸ In pausa") for t in harness.telegram.sent())
    assert not harness.bot.lock.held()
    assert harness.bot.app.running is False


def test_a_heartbeat_still_being_written_at_the_stop_does_not_outlive_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Database calls run in threads, which cancelling their task does not stop: the stop
    # waits for them, or a late "running" would land after "stopped".
    monkeypatch.setattr(bot_module, "HEARTBEAT_SECONDS", 0.01)
    harness = Harness.build(world)
    panel = harness.bot.panel
    beating, stopped = threading.Event(), threading.Event()
    real_beat, real_stopped = panel.beat, panel.stopped

    def slow_beat(started_at: datetime, users: int) -> None:
        beating.set()
        stopped.wait(0.5)  # if the stop did not wait, "stopped" would be written meanwhile
        real_beat(started_at, users)

    def stopped_and_told(started_at: datetime) -> None:
        real_stopped(started_at)
        stopped.set()

    monkeypatch.setattr(panel, "beat", slow_beat)
    monkeypatch.setattr(panel, "stopped", stopped_and_told)

    async def main() -> None:
        task = asyncio.create_task(harness.bot.run())
        for _ in range(500):
            if beating.is_set():
                break
            await asyncio.sleep(0.01)
        harness.bot.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(main())
    assert beating.is_set()
    with world.db.transaction() as s:
        assert s.get_one(Heartbeat, "telegram").status == "stopped"
    assert not harness.bot.lock.held()


def test_a_second_bot_waits_for_the_lock(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_module, "LOCK_RETRY_SECONDS", 0.01)
    harness = Harness.build(world)
    harness.bot.lock = type(  # held by another process
        "Busy", (), {"acquire": lambda self: False, "held": lambda self: False}
    )()

    async def main() -> None:
        task = asyncio.create_task(harness.bot.run())
        await asyncio.sleep(0.05)
        assert not task.done()
        assert harness.telegram.calls == []  # it never polled
        harness.bot.stop()
        await asyncio.wait_for(task, 5)

    asyncio.run(main())
