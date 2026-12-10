"""Commands from Telegram executed by the engine, on both databases."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from ksb.core.enums import (
    CloseReason,
    CommandName,
    CommandStatus,
    Mode,
    OrderRole,
    PositionSide,
    PositionStatus,
)
from ksb.db.models import Command, EquitySnapshot, Event, Position, RiskDecision
from ksb.db.session import system_state
from ksb.execution.adapters.base import ExchangeUnavailable
from ksb.portfolio.equity import check_losses, value_portfolio
from ksb.risk.limits import current_limits
from ksb.runtime.errors import StartupRefused
from tests.support.factories import BTC, ETH
from tests.support.world import MODE, World

D = Decimal
USER = 4242


def _queue(world: World, name: CommandName, args: dict[str, Any] | None = None, **kw: Any) -> int:
    expires_in = kw.pop("expires_in", 60)
    with world.db.transaction() as s:
        command = Command(
            user_id=USER,
            chat_id=USER,
            name=name.value,
            args=args or {},
            status=kw.pop("status", CommandStatus.QUEUED),
            expires_at=world.clock.now() + timedelta(seconds=expires_in),
        )
        s.add(command)
        s.flush()
        return command.id


def _command(world: World, command_id: int) -> Command:
    with world.db.transaction() as s:
        return s.get_one(Command, command_id)


def _text(world: World, command_id: int) -> str:
    result = _command(world, command_id).result or {}
    return str(result.get("text", ""))


def _check(world: World) -> tuple[str, ...]:
    """The loss limits crossed now, as the engine and the guardian see them."""
    quotes = {symbol: world.exchange.fetch_quote(symbol) for symbol in (BTC, ETH)}
    with world.db.transaction() as s:
        valuation = value_portfolio(
            s,
            MODE,
            quotes,
            fee_rate=D("0.001"),
            stop_slippage=D("0.005"),
            venue=world.engine.venue,
        )
        limits = current_limits(s, world.settings)
        return check_losses(s, MODE, world.clock.now(), valuation, limits).breaches


# ---------------------------------------------------------------------- queue


def test_close_sells_the_positions_on_the_symbol_and_records_the_decision(world: World) -> None:
    btc = world.open_position()
    eth = world.open_position(
        symbol=ETH, quantity="0.1", limit="3015", stop="2900", take_profit=None
    )
    command_id = _queue(world, CommandName.CLOSE, {"symbol": BTC})

    assert world.commands.run() == 1

    command = _command(world, command_id)
    assert command.status is CommandStatus.DONE
    assert "BTC/USDC (trend): chiusa" in _text(world, command_id)
    closed = world.position(btc)
    assert (closed.status, closed.close_reason) == (PositionStatus.CLOSED, CloseReason.MANUAL)
    assert world.position(eth).status is PositionStatus.OPEN
    assert world.active_on_exchange(BTC) == []  # the stop went with the position
    with world.db.transaction() as s:
        decision = s.scalars(
            select(RiskDecision).where(RiskDecision.command_id == command_id)
        ).one()
        assert decision.approved
        event = s.scalars(select(Event).where(Event.event_type == "command_executed")).one()
        assert event.actor == f"telegram:{USER}"


def test_closeall_closes_everything_and_reminds_that_entries_go_on(world: World) -> None:
    world.open_position()
    world.open_position(symbol=ETH, quantity="0.1", limit="3015", stop="2900", take_profit=None)
    command_id = _queue(world, CommandName.CLOSE_ALL)

    world.commands.run()

    with world.db.transaction() as s:
        statuses = set(s.scalars(select(Position.status)))
    assert statuses == {PositionStatus.CLOSED}
    text = _text(world, command_id)
    assert text.count("chiusa") == 2
    assert "/pause" in text


def test_nothing_to_close_is_an_answer_not_an_error(world: World) -> None:
    command_id = _queue(world, CommandName.CLOSE, {"symbol": BTC})

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.DONE
    assert "Nessuna posizione" in _text(world, command_id)


def test_an_expired_command_is_never_executed(world: World) -> None:
    position_id = world.open_position()
    command_id = _queue(world, CommandName.CLOSE_ALL, expires_in=60)
    world.clock.advance(61)

    assert world.commands.run() == 0

    assert _command(world, command_id).status is CommandStatus.QUEUED  # the bot expires it
    assert world.position(position_id).status is PositionStatus.OPEN


def test_a_command_is_taken_once(world: World) -> None:
    world.open_position()
    command_id = _queue(world, CommandName.CLOSE_ALL)

    assert world.commands._claim(command_id)
    assert not world.commands._claim(command_id)


def test_a_failure_while_closing_is_answered_and_asks_for_a_reconciliation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.open_position()

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(world.engine, "close_position", broken)
    command_id = _queue(world, CommandName.CLOSE_ALL)

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.FAILED
    assert "errore interno" in _text(world, command_id)
    assert world.commands.reconcile_needed


def test_commands_left_executing_by_a_stopped_engine_are_marked_failed(world: World) -> None:
    command_id = _queue(world, CommandName.CLOSE_ALL, status=CommandStatus.EXECUTING)

    assert world.commands.recover() == 1

    command = _command(world, command_id)
    assert command.status is CommandStatus.FAILED
    assert "interrotto" in (command.error or "")


# ---------------------------------------------------------------------- cancel


def test_cancel_never_removes_a_stop(world: World) -> None:
    position_id = world.open_position()
    [stop] = world.orders(position_id, OrderRole.STOP_LOSS)
    command_id = _queue(world, CommandName.CANCEL, {"order_id": stop.id})

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.FAILED
    assert "/close BTC/USDC" in _text(world, command_id)
    assert stop.client_order_id in world.active_on_exchange()


def test_cancel_refuses_finished_and_unknown_orders(world: World) -> None:
    position_id = world.open_position()
    [entry] = world.orders(position_id, OrderRole.ENTRY)
    done = _queue(world, CommandName.CANCEL, {"order_id": entry.id})
    unknown = _queue(world, CommandName.CANCEL, {"order_id": 999_999})

    world.commands.run()

    assert "già concluso" in _text(world, done)
    assert "non trovato" in _text(world, unknown)


def test_cancel_of_an_entry_not_sent_yet_frees_the_slot(world: World) -> None:
    position_id = world.prepare_entry()
    [entry] = world.orders(position_id, OrderRole.ENTRY)
    command_id = _queue(world, CommandName.CANCEL, {"order_id": entry.id})

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.DONE
    assert world.position(position_id).status is PositionStatus.CLOSED
    assert world.exchange.count("place_order") == 0


# ---------------------------------------------------------------------- mode


def test_the_mode_changes_after_the_check_of_the_new_exchange(world: World) -> None:
    checked: list[Mode] = []
    world.commands.check_mode = checked.append
    command_id = _queue(world, CommandName.MODE, {"target": "testnet"})

    world.commands.run()

    assert checked == [Mode.TESTNET]
    assert _command(world, command_id).status is CommandStatus.DONE
    assert world.commands.switched_to is Mode.TESTNET
    with world.db.transaction() as s:
        state = system_state(s)
        assert (state.mode, state.updated_by) == (Mode.TESTNET, f"telegram:{USER}")


def test_the_mode_stays_when_the_new_exchange_is_not_ready(world: World) -> None:
    def not_ready(_mode: Mode) -> None:
        raise StartupRefused("mancano le chiavi del testnet")

    world.commands.check_mode = not_ready
    no_keys = _queue(world, CommandName.MODE, {"target": "testnet"})
    world.commands.run()

    def no_answer(_mode: Mode) -> None:
        raise ExchangeUnavailable("timeout")

    world.commands.check_mode = no_answer
    down = _queue(world, CommandName.MODE, {"target": "testnet"})
    world.commands.run()

    assert "mancano le chiavi" in _text(world, no_keys)
    assert "timeout" in _text(world, down)
    assert world.commands.switched_to is None
    with world.db.transaction() as s:
        assert system_state(s).mode is MODE


def test_the_mode_stays_while_something_is_open(world: World) -> None:
    world.open_position()
    command_id = _queue(world, CommandName.MODE, {"target": "testnet"})

    world.commands.run()

    assert "1 posizioni" in _text(world, command_id)
    assert world.commands.switched_to is None


def _live_command(world: World, *, requires: bool, confirmed: bool, twice: bool) -> int:
    args: dict[str, Any] = {"target": "live"}
    if twice:
        args["confirmations"] = 2
    with world.db.transaction() as s:
        command = Command(
            user_id=USER,
            chat_id=USER,
            name=CommandName.MODE.value,
            args=args,
            status=CommandStatus.QUEUED,
            requires_confirmation=requires,
            confirmed_at=world.clock.now() if confirmed else None,
            expires_at=world.clock.now() + timedelta(seconds=60),
        )
        s.add(command)
        s.flush()
        return command.id


@pytest.mark.parametrize(
    ("requires", "confirmed", "twice"),
    [
        (False, False, False),  # queued without any confirmation
        (False, False, True),  # claims two confirmations, but was never confirmed
        (True, True, False),  # confirmed once
    ],
)
def test_live_needs_two_confirmations_recorded_on_the_command(
    world: World, requires: bool, confirmed: bool, twice: bool
) -> None:
    checked: list[Mode] = []
    world.commands.check_mode = checked.append
    command_id = _live_command(world, requires=requires, confirmed=confirmed, twice=twice)

    world.commands.run()

    assert "due conferme" in _text(world, command_id)
    assert checked == [] and world.commands.switched_to is None
    with world.db.transaction() as s:
        assert system_state(s).mode is MODE


def test_live_confirmed_twice_is_checked_then_switched_to(world: World) -> None:
    checked: list[Mode] = []
    world.commands.check_mode = checked.append
    command_id = _live_command(world, requires=True, confirmed=True, twice=True)

    world.commands.run()

    assert checked == [Mode.LIVE]
    assert world.commands.switched_to is Mode.LIVE
    text = _text(world, command_id)
    assert "paper → live" in text
    assert "Capitale assegnato al bot in live: 0 USDC" in text
    assert "ksb capital deposit" in text


def test_live_with_an_unsafe_key_is_not_switched_to(world: World) -> None:
    def unsafe(_mode: Mode) -> None:
        raise StartupRefused("chiave API di Binance non sicura per il live: prelievi")

    world.commands.check_mode = unsafe
    command_id = _live_command(world, requires=True, confirmed=True, twice=True)

    world.commands.run()

    assert "prelievi" in _text(world, command_id)
    with world.db.transaction() as s:
        assert system_state(s).mode is MODE


# ---------------------------------------------------------------------- resume


def _halt(world: World, reason: str = "daily") -> None:
    with world.db.transaction() as s:
        state = system_state(s)
        state.halted_until = world.clock.now() + timedelta(hours=23)
        state.halt_reason = reason


def test_resume_lifts_the_kill_switch_and_restarts_the_crossed_limit(world: World) -> None:
    world.add_snapshot(ago=timedelta(hours=25), equity="10400")  # -3.8% in 24 hours
    _halt(world)
    assert _check(world) == ("daily",)
    command_id = _queue(world, CommandName.RESUME, {"halt": True})

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.DONE
    assert "perdita su 24 ore" in _text(world, command_id)
    with world.db.transaction() as s:
        state = system_state(s)
        assert state.entries_allowed(world.clock.now())
        sources = list(s.scalars(select(EquitySnapshot.source).order_by(EquitySnapshot.id)))
    assert sources == ["test", "reset:d"]
    assert _check(world) == ()  # the next check does not block again
    world.clock.advance(23 * 3600)
    assert _check(world) == ()  # nor later, while the 24 hours run from the resume


def test_resume_keeps_counting_the_limits_that_were_not_crossed(world: World) -> None:
    world.add_snapshot(ago=timedelta(days=6), equity="10500")  # -4.8% in 7 days: within 6%
    world.add_snapshot(ago=timedelta(hours=25), equity="10350")  # -3.4% in 24 hours
    _halt(world)

    _queue(world, CommandName.RESUME, {"halt": True})
    world.commands.run()

    with world.db.transaction() as s:
        reset = s.scalars(select(EquitySnapshot.source).order_by(EquitySnapshot.id.desc())).first()
    assert reset == "reset:d"  # the week still counts the loss
    with world.db.transaction() as s:
        s.add(
            Position(
                mode=MODE,
                venue=world.engine.venue,
                strategy="trend",
                symbol=BTC,
                side=PositionSide.LONG,
                status=PositionStatus.CLOSED,
                realized_pnl=D("-150"),
                closed_at=world.clock.now(),
            )
        )
    assert _check(world) == ("weekly",)  # 10500 -> 9850: the weekly limit, not a new day


def test_resume_does_not_lift_a_block_the_user_did_not_see(world: World) -> None:
    _halt(world)
    command_id = _queue(world, CommandName.RESUME, {"pause": True})  # asked when only paused

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.FAILED
    assert "kill switch" in _text(world, command_id)
    with world.db.transaction() as s:
        assert system_state(s).halted_until is not None


def test_the_drawdown_lock_needs_the_double_confirmation(world: World) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="12000")  # -16.7%
    with world.db.transaction() as s:
        system_state(s).locked = True
    single = _queue(world, CommandName.RESUME, {"halt": True})
    world.commands.run()
    assert "doppia conferma" in _text(world, single)

    double = _queue(world, CommandName.RESUME, {"drawdown": True})
    world.commands.run()

    assert _command(world, double).status is CommandStatus.DONE
    with world.db.transaction() as s:
        assert not system_state(s).locked
        reset = s.scalars(select(EquitySnapshot).order_by(EquitySnapshot.id.desc())).first()
        assert reset is not None
        assert (reset.source, reset.high_water_mark) == ("reset:p", reset.equity)
    assert _check(world) == ()  # the peak restarts from here


@pytest.mark.parametrize(
    ("peak", "breaches"),
    [
        ("11700", ()),  # floor 9 945: 55 above, more than half the 100 of a trade
        ("11740", ("drawdown",)),  # floor 9 979: 21 above
        ("12000", ("drawdown",)),  # beyond the limit
    ],
)
def test_flat_within_half_a_trade_of_the_floor_counts_as_the_drawdown_limit(
    world: World, peak: str, breaches: tuple[str, ...]
) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high=peak)

    assert _check(world) == breaches


def test_resume_from_a_lock_near_the_drawdown_floor_restarts_the_peak(world: World) -> None:
    world.add_snapshot(ago=timedelta(minutes=10), equity="10000", high="11740")  # 21 above
    with world.db.transaction() as s:
        system_state(s).locked = True
    command_id = _queue(world, CommandName.RESUME, {"drawdown": True})

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.DONE
    with world.db.transaction() as s:
        assert not system_state(s).locked
    assert _check(world) == ()  # 15% of room again, not locked at the next check


def test_resume_needs_prices(world: World) -> None:
    world.open_position()
    _halt(world)
    world.exchange.fail_next("quote", ExchangeUnavailable("timeout"))
    command_id = _queue(world, CommandName.RESUME, {"halt": True})

    world.commands.run()

    assert _command(world, command_id).status is CommandStatus.FAILED
    with world.db.transaction() as s:
        assert system_state(s).halted_until is not None
