"""The bot's database side (actions.Panel): results by period, and confirmations that race."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import update

from ksb.core.enums import CommandName, CommandStatus, PositionStatus
from ksb.db.models import Command, Position
from ksb.telegram_bot.actions import Panel, Step
from tests.support.world import World

D = Decimal
USER = 4242


def _panel(world: World) -> Panel:
    return Panel(db=world.db, settings=world.settings, clock=world.clock)


def _close(world: World, position_id: int, pnl: str, at: datetime) -> None:
    with world.db.transaction() as s:
        s.execute(
            update(Position)
            .where(Position.id == position_id)
            .values(
                status=PositionStatus.CLOSED,
                realized_pnl=D(pnl),
                closed_at=at,
                quantity=D(0),
                cost_basis_quote=D(0),
            )
        )


def test_pnl_counts_the_trades_closed_in_the_local_day_week_and_month(world: World) -> None:
    # The clock: Thursday 3 December 2026, 09:00 in Rome.
    panel = _panel(world)
    for pnl, closed_at in (
        ("25.50", datetime(2026, 12, 3, 7, 30, tzinfo=UTC)),
        ("-10", datetime(2026, 11, 30, 9, 0, tzinfo=UTC)),
        ("40", datetime(2026, 11, 29, 22, 59, tzinfo=UTC)),  # Sunday 23:59 in Rome
    ):
        _close(world, world.open_position(), pnl, closed_at)  # one slot: one after the other

    day, week, month = (panel.pnl(p) for p in ("oggi", "settimana", "mese"))

    assert (day.realized, day.trades, day.wins, day.losses) == (D("25.50"), 1, 1, 0)
    assert (week.realized, week.trades) == (D("15.50"), 2)
    assert week.since == datetime(2026, 11, 29, 23, 0, tzinfo=UTC)  # Monday 00:00 in Rome
    assert (month.realized, month.trades) == (D("25.50"), 1)  # Monday was still November
    assert month.since == datetime(2026, 11, 30, 23, 0, tzinfo=UTC)  # 1 December, Rome


def test_an_entry_never_filled_is_not_a_trade(world: World) -> None:
    position_id = world.prepare_entry()
    with world.db.transaction() as s:
        position = s.get_one(Position, position_id)
        position.status = PositionStatus.CLOSED
        position.closed_at = world.clock.now()

    assert _panel(world).pnl("oggi").trades == 0


def test_the_equity_change_leaves_deposits_out(world: World) -> None:
    world.add_snapshot(ago=timedelta(hours=30), equity="10000")
    world.add_snapshot(ago=timedelta(hours=1), equity="10300")  # 200 of it deposited
    with world.db.transaction() as s:
        from ksb.core.enums import CapitalEventKind
        from ksb.db.models import CapitalEvent

        s.add(
            CapitalEvent(
                mode=world.engine.mode,
                ts=world.clock.now() - timedelta(hours=2),
                kind=CapitalEventKind.DEPOSIT,
                amount=D("200"),
                asset="USDC",
                actor="test",
            )
        )

    view = _panel(world).last_24h()

    assert view.change == D("100")
    assert round(view.change_pct or 0, 2) == D("0.98")  # 100 on 10.000 + 200 deposited
    assert view.equity == D("10300")


def test_two_taps_on_the_same_confirmation_act_once(world: World) -> None:
    panel = _panel(world)
    pending = panel.request(user_id=USER, chat_id=USER, name=CommandName.CLOSE_ALL)

    first = panel.confirm(pending.token, USER)
    second = panel.confirm(pending.token, USER)

    assert (first.step, second.step) == (Step.QUEUED, Step.USED)
    assert panel.cancel(pending.token, USER) is False
    assert panel.confirm("no-such-token", USER).step is Step.UNKNOWN
    assert panel.state(pending.command_id).status is CommandStatus.QUEUED


def test_a_tap_after_the_deadline_expires_the_command(world: World) -> None:
    panel = _panel(world)
    pending = panel.request(user_id=USER, chat_id=USER, name=CommandName.CLOSE_ALL)
    world.clock.advance(60)

    assert panel.confirm(pending.token, USER).step is Step.EXPIRED
    assert panel.state(pending.command_id).status is CommandStatus.EXPIRED
    assert panel.expire_pending(pending.command_id) is False


def test_the_engine_and_the_expiry_cannot_both_win(world: World) -> None:
    panel = _panel(world)
    taken = panel.queue(user_id=USER, chat_id=USER, name=CommandName.CLOSE_ALL)
    late = panel.queue(user_id=USER, chat_id=USER, name=CommandName.CLOSE_ALL)

    assert world.commands._claim(taken)
    world.clock.advance(60)
    assert panel.expire_queued(taken) is False  # the engine has it
    assert panel.expire_queued(late) is True
    assert world.commands._claim(late) is False
    with world.db.transaction() as s:
        statuses = {c.id: c.status for c in s.query(Command)}
    assert statuses == {taken: CommandStatus.EXECUTING, late: CommandStatus.EXPIRED}


def test_only_engine_commands_are_queued_for_the_engine(world: World) -> None:
    panel = _panel(world)
    try:
        panel.queue(user_id=USER, chat_id=USER, name=CommandName.RISK)
    except ValueError:
        pass
    else:
        raise AssertionError("RISK queued for the engine")
