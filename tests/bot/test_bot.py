"""The Telegram bot end to end, on a fake Telegram and both databases.

The real ``ControlBot`` and ``Panel`` run against the World's engine: a command is
written by the bot, confirmed with its buttons, executed by ``world.commands`` (the
engine's executor) and its outcome followed back to the chat.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs
from telegram.error import NetworkError

from ksb.core.enums import (
    CommandName,
    CommandStatus,
    Mode,
    OrderRole,
    PositionStatus,
)
from ksb.db.models import Command
from ksb.db.session import system_state
from ksb.risk.limits import current_limits
from ksb.telegram_bot import texts
from ksb.telegram_bot.backtests import Outcome
from ksb.validation.strategies import strategy_enabled
from tests.support.factories import BTC, ETH
from tests.support.fake_telegram import OTHER_USER, STRANGER, USER, Harness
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


def commands(world: World) -> list[Command]:
    with world.db.transaction() as s:
        return list(s.scalars(select(Command).order_by(Command.id)))


def last_command(world: World) -> Command:
    return commands(world)[-1]


# ====================================================================== access


def test_strangers_and_group_chats_get_no_answer_and_are_logged(world: World) -> None:
    async def scenario(h: Harness) -> None:
        with capture_logs() as logs:
            assert await h.send("/status", user=STRANGER) == []
            assert await h.send("/closeall", user=STRANGER) == []  # once a minute in the log
            assert await h.send("/status", chat_type="group", chat_id=-100) == []
            h.monotonic[0] += 61
            assert await h.send("/pause", user=STRANGER) == []
        ignored = [entry for entry in logs if entry["event"] == "telegram_update_ignored"]
        assert [(e["reason"], e["user_id"]) for e in ignored] == [
            ("not_allowed", STRANGER),
            ("not_private", USER),
            ("not_allowed", STRANGER),
        ]
        assert h.telegram.calls == []  # not even an answer: nothing reveals the bot
        with world.db.transaction() as s:
            assert not system_state(s).paused
        assert commands(world) == []

    run(world, scenario)


def test_an_allowed_user_gets_the_help(world: World) -> None:
    async def scenario(h: Harness) -> None:
        [answer] = await h.send("/start")
        assert answer.startswith("🤖 Kalarz Signals BOT · PAPER")
        assert "/closeall" in answer
        assert await h.send("/help") == [answer]
        assert await h.send("/nonexistent") == ["Comando sconosciuto: /help per l'elenco."]
        assert await h.send("ciao") == ["Comando sconosciuto: /help per l'elenco."]

    run(world, scenario)


def test_a_late_command_is_ignored_except_the_pause(world: World) -> None:
    world.open_position()

    async def scenario(h: Harness) -> None:
        [answer] = await h.send("/closeall", age=90)
        assert answer.startswith("Comando ignorato: arrivato con 90 secondi di ritardo")
        assert commands(world) == []
        [answer] = await h.send("/pause", age=600)
        assert answer.startswith("⏸ In pausa")
        with world.db.transaction() as s:
            assert system_state(s).paused

    run(world, scenario)


def test_an_edited_message_is_not_a_new_command(world: World) -> None:
    world.open_position()

    async def scenario(h: Harness) -> None:
        update = {
            "update_id": 77,
            "edited_message": {
                "message_id": 5,
                "date": int(world.clock.now().timestamp()),
                "edit_date": int(world.clock.now().timestamp()),
                "chat": {"id": USER, "type": "private", "first_name": "K"},
                "from": {"id": USER, "is_bot": False, "first_name": "K"},
                "text": "/closeall",
                "entities": [{"type": "bot_command", "offset": 0, "length": 9}],
            },
        }
        await h._process(update)
        assert h.telegram.calls == []
        assert commands(world) == []

    run(world, scenario)


# ====================================================================== reading


def test_status_balance_positions_orders_and_pnl(world: World) -> None:
    position_id = world.open_position()
    [stop] = world.orders(position_id, OrderRole.STOP_LOSS)

    async def scenario(h: Harness) -> None:
        [status] = await h.send("/status")
        assert status.startswith("PAPER · stato\nIngressi: ✅ consentiti")
        assert "Posizioni 1 · ordini aperti 2" in status

        [balance] = await h.send("/balance")
        assert "Assegnato 10.000,00 USDC" in balance

        [positions] = await h.send("/positions")
        assert f"#{position_id} BTC/USDC (trend)" in positions
        assert "Ora 89.990,00" in positions
        assert "stop 88.200,00 · target 93.600,00" in positions

        [orders] = await h.send("/orders")
        assert f"#{stop.id} BTC/USDC stop (vendita)" in orders

        [pnl] = await h.send("/pnl")
        assert pnl.startswith("PAPER · PnL oggi")
        assert "Nessun trade chiuso." in pnl
        assert (await h.send("/pnl settimana"))[0].startswith("PAPER · PnL questa settimana")
        assert await h.send("/pnl anno") == ["Uso: /pnl oppure /pnl oggi|settimana|mese"]

        h.prices.broken = True
        [positions] = await h.send("/positions")
        assert "Prezzi attuali non disponibili." in positions

    run(world, scenario)


def test_nothing_open_reads_as_such(world: World) -> None:
    async def scenario(h: Harness) -> None:
        assert await h.send("/positions") == ["PAPER · nessuna posizione aperta."]
        assert await h.send("/orders") == ["PAPER · nessun ordine aperto."]
        assert await h.send("/closeall") == ["PAPER · nessuna posizione del bot da chiudere."]
        assert h.prices.calls == 0

    run(world, scenario)


def test_the_database_down_is_answered(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(h: Harness) -> None:
        def down() -> Any:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

        def bug() -> Any:
            raise RuntimeError("bug")

        monkeypatch.setattr(h.bot.panel, "status", down)
        assert await h.send("/status") == [
            "⚠️ Database non raggiungibile: comando non eseguito. Riprova tra poco."
        ]
        monkeypatch.setattr(h.bot.panel, "status", bug)
        with capture_logs():
            [said] = await h.send("/status")
            assert said.startswith("⚠️ Errore interno, dettagli nei log.")

    run(world, scenario)


# ====================================================================== pause and resume


def test_pause_at_once_and_resume_after_a_confirmation(world: World) -> None:
    async def scenario(h: Harness) -> None:
        [paused] = await h.send("/pause")
        assert paused.startswith("⏸ In pausa: niente nuovi ingressi.")
        [again] = await h.send("/pause")
        assert again.startswith("⏸ Già in pausa dal ")

        [question] = await h.send("/resume")
        assert question == "Tolgo la pausa?\nConferma entro 60 secondi."
        with world.db.transaction() as s:
            assert system_state(s).paused  # nothing happens before the tap

        said = await h.tap(h.button("Conferma"))
        assert said == ["Tolgo la pausa?\n▶️ Pausa tolta: nuovi ingressi di nuovo consentiti."]
        with world.db.transaction() as s:
            state = system_state(s)
            assert not state.paused
            assert state.updated_by == f"telegram:{USER}"
        assert last_command(world).status is CommandStatus.DONE

        assert await h.send("/resume") == [
            "Nessun blocco attivo: gli ingressi sono già consentiti."
        ]

    run(world, scenario)


def test_the_kill_switch_is_lifted_by_the_engine(world: World) -> None:
    with world.db.transaction() as s:
        state = system_state(s)
        state.halted_until = world.clock.now() + timedelta(hours=20)
        state.halt_reason = "perdita su 24 ore"

    async def scenario(h: Harness) -> None:
        [question] = await h.send("/resume")
        assert question.startswith("Tolgo il kill switch (perdita su 24 ore)?")
        assert "ripartono dall'equity attuale" in question

        [queued] = await h.tap(h.button("Conferma"))
        assert queued.endswith("⏳ Confermato: in attesa dell'engine…")
        command = last_command(world)
        assert (command.name, command.status) == (CommandName.RESUME.value, CommandStatus.QUEUED)
        assert command.args == {"pause": False, "halt": True}

        assert world.commands.run() == 1
        [outcome] = await h.advance(2)
        assert outcome.startswith("▶️ Tolto: kill switch.")
        with world.db.transaction() as s:
            assert system_state(s).entries_allowed(world.clock.now())

    run(world, scenario)


def test_the_drawdown_lock_takes_two_confirmations(world: World) -> None:
    with world.db.transaction() as s:
        state = system_state(s)
        state.locked = True
        state.lock_reason = "drawdown 16%"

    async def scenario(h: Harness) -> None:
        [question] = await h.send("/resume")
        assert question.startswith("Tolgo il blocco per drawdown (drawdown 16%)?")

        [second] = await h.tap(h.button("Conferma"))
        assert "🔒 Seconda conferma." in second
        assert last_command(world).status is CommandStatus.PENDING_CONFIRMATION
        assert [label for label, _ in h.telegram.buttons()] == [
            "✅ Sì, confermo ancora",
            "✖️ Annulla",
        ]

        [queued] = await h.tap(h.button("Sì, confermo"))
        assert queued.endswith("⏳ Confermato: in attesa dell'engine…")
        command = last_command(world)
        assert command.status is CommandStatus.QUEUED
        assert command.args["drawdown"] is True

        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome.startswith("▶️ Tolto: blocco per drawdown.")
        with world.db.transaction() as s:
            assert not system_state(s).locked

    run(world, scenario)


def test_the_second_confirmation_expires_too(world: World) -> None:
    with world.db.transaction() as s:
        system_state(s).locked = True

    async def scenario(h: Harness) -> None:
        await h.send("/resume")
        await h.tap(h.button("Conferma"))
        said = await h.advance(61)
        assert len(said) == 1
        assert said[0].endswith("⌛ Scaduto: nessuna azione. Ridai il comando se serve.")
        assert last_command(world).status is CommandStatus.EXPIRED
        with world.db.transaction() as s:
            assert system_state(s).locked

    run(world, scenario)


# ====================================================================== confirmations


def test_closeall_is_confirmed_then_executed_by_the_engine(world: World) -> None:
    position_id = world.open_position()

    async def scenario(h: Harness) -> None:
        [question] = await h.send("/closeall")
        assert question.startswith("PAPER · chiudo a mercato TUTTE le 1 posizioni (BTC/USDC)?")
        assert "Non mette in pausa" in question
        assert world.position(position_id).status is PositionStatus.OPEN

        [queued] = await h.tap(h.button("Conferma"))
        assert "⏳ Confermato" in queued
        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome.startswith("• BTC/USDC (trend): chiusa")
        assert "/pause per fermarli" in outcome
        assert world.position(position_id).status is PositionStatus.CLOSED
        reply = h.telegram.calls[-1].params["reply_parameters"]
        assert reply["message_id"] == h.telegram.last_message()["message_id"] - 1

    run(world, scenario)


def test_close_takes_the_symbol_in_several_spellings(world: World) -> None:
    position_id = world.open_position()

    async def scenario(h: Harness) -> None:
        for spelling in ("btc", "BTC/USDC", "btcusdc", "BTC-USDC"):
            [question] = await h.send(f"/close {spelling}")
            assert question.startswith(
                f"Chiudo a mercato BTC/USDC (#{position_id} 0,00999)?"
            )  # fee paid in BTC
        assert await h.send("/close DOGE") == [
            "Simbolo DOGE non riconosciuto. Paniere: BTC/USDC, ETH/USDC."
        ]
        assert await h.send("/close ETH") == ["PAPER · nessuna posizione del bot su ETH/USDC."]
        assert await h.send("/close") == ["Uso: /close SIMBOLO, es. /close BTC"]

        await h.tap(h.button("Conferma"))  # the last question
        command = last_command(world)
        assert (command.name, command.args) == (CommandName.CLOSE.value, {"symbol": BTC})

    run(world, scenario)


def test_a_confirmation_not_given_in_a_minute_expires(world: World) -> None:
    position_id = world.open_position()

    async def scenario(h: Harness) -> None:
        await h.send("/closeall")
        ok = h.button("Conferma")
        said = await h.advance(61)
        assert len(said) == 1
        assert said[0].endswith("⌛ Scaduto: nessuna azione. Ridai il comando se serve.")
        assert last_command(world).status is CommandStatus.EXPIRED

        said = await h.tap(ok)  # a late tap on the old button (a client that did not refresh)
        assert said[0] == "Già gestito."
        assert world.commands.run() == 0
        assert world.position(position_id).status is PositionStatus.OPEN

    run(world, scenario)


def test_cancel_and_a_second_tap_do_nothing(world: World) -> None:
    position_id = world.open_position()

    async def scenario(h: Harness) -> None:
        await h.send("/closeall")
        ok, no = h.button("Conferma"), h.button("Annulla")
        said = await h.tap(no)
        assert said[0].endswith("✖️ Annullato.")
        assert last_command(world).status is CommandStatus.CANCELLED
        assert h.telegram.buttons() == []  # the buttons are gone
        assert await h.tap(ok) == ["Già gestito."]  # a phone still showing them
        assert h.telegram.last_message()["text"].endswith("✖️ Annullato.")  # left as it was
        assert last_command(world).status is CommandStatus.CANCELLED
        assert world.commands.run() == 0
        assert world.position(position_id).status is PositionStatus.OPEN

    run(world, scenario)


def test_a_double_tap_confirms_once(world: World) -> None:
    world.open_position()

    async def scenario(h: Harness) -> None:
        await h.send("/closeall")
        ok = h.button("Conferma")
        await h.tap(ok)
        assert await h.tap(ok) == ["Già gestito."]
        queued = [c for c in commands(world) if c.status is CommandStatus.QUEUED]
        assert len(queued) == 1
        assert "⏳ Confermato" in h.telegram.last_message()["text"]  # not overwritten
        assert h.telegram.buttons() == []

    run(world, scenario)


def test_a_double_tap_leaves_the_outcome_on_the_message(world: World) -> None:
    async def scenario(h: Harness) -> None:
        await h.send("/risk risk_per_trade_pct 0,5")
        ok = h.button("Conferma")
        [done] = await h.tap(ok)
        assert done.endswith("✅ rischio per trade %: 1 → 0,5. Vale dai prossimi ingressi.")
        assert await h.tap(ok) == ["Già gestito."]
        assert h.telegram.last_message()["text"] == done  # the outcome is still there
        assert len(commands(world)) == 1

    run(world, scenario)


def test_a_tap_answered_too_late_still_acts(world: World) -> None:
    """After a restart Telegram refuses to answer an old tap: the tap acts all the same,
    if its confirmation has not expired."""
    position_id = world.open_position()

    async def scenario(h: Harness) -> None:
        await h.send("/closeall")
        h.telegram.fail(
            "answerCallbackQuery",
            400,
            "Bad Request: query is too old and response timeout expired or query id is invalid",
        )
        [queued] = await h.tap(h.button("Conferma"))
        assert "⏳ Confermato" in queued
        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome.startswith("• BTC/USDC (trend): chiusa")
        assert world.position(position_id).status is PositionStatus.CLOSED

    run(world, scenario)


def test_the_outcome_arrives_even_if_the_question_cannot_be_updated(world: World) -> None:
    position_id = world.open_position()

    async def scenario(h: Harness) -> None:
        await h.send("/closeall")
        h.telegram.fail("editMessageText", NetworkError("connection reset"))
        with capture_logs():
            said = await h.tap(h.button("Conferma"))
        assert said == [texts.error()]  # the alert of the failed handler
        assert last_command(world).status is CommandStatus.QUEUED
        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome.startswith("• BTC/USDC (trend): chiusa")
        assert world.position(position_id).status is PositionStatus.CLOSED

        waiting = world.prepare_entry(symbol=ETH, quantity="0.1", limit="3015", stop="2900")
        [intent] = world.orders(waiting, OrderRole.ENTRY)
        h.telegram.fail("sendMessage", NetworkError("connection reset"))
        with capture_logs():
            said = await h.send(f"/cancel {intent.id}")  # "sent to the engine" is lost
        assert said == [texts.error()]
        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome == f"Ordine {intent.id} (ETH/USDC) cancellato."

    run(world, scenario)


def test_a_confirmation_belongs_to_who_gave_the_command(world: World) -> None:
    world.open_position()

    async def scenario(h: Harness) -> None:
        await h.send("/closeall")
        ok = h.button("Conferma")
        assert await h.tap(ok, user=OTHER_USER) == ["Questa conferma è per chi ha dato il comando."]
        assert await h.tap(ok, user=STRANGER) == []
        assert last_command(world).status is CommandStatus.PENDING_CONFIRMATION
        await h.tap(ok)
        assert last_command(world).status is CommandStatus.QUEUED

    run(world, scenario, allowed=[USER, OTHER_USER])


def test_an_engine_command_not_taken_in_a_minute_expires(world: World) -> None:
    position_id = world.open_position()

    async def scenario(h: Harness) -> None:
        await h.send("/closeall")
        await h.tap(h.button("Conferma"))
        said = await h.advance(65)
        assert said == [
            "⌛ L'engine non ha preso il comando entro 60 secondi (fermo o occupato): "
            "nessuna azione. Controlla /status e ridai il comando."
        ]
        assert last_command(world).status is CommandStatus.EXPIRED
        assert world.commands.run() == 0  # the engine comes back later: nothing happens
        assert world.position(position_id).status is PositionStatus.OPEN

    run(world, scenario)


# ====================================================================== risk and strategies


def test_risk_limits_change_after_a_confirmation_and_within_the_caps(world: World) -> None:
    async def scenario(h: Harness) -> None:
        [limits] = await h.send("/risk")
        assert "rischio per trade %: 1 · 1 · 2" in limits

        [question] = await h.send("/risk risk_per_trade_pct 0,5")
        assert question.startswith("Cambio rischio per trade %: 1 → 0,5?")
        with world.db.transaction() as s:
            assert current_limits(s, world.settings).risk_per_trade_pct == 1
        [done] = await h.tap(h.button("Conferma"))
        assert done.endswith("✅ rischio per trade %: 1 → 0,5. Vale dai prossimi ingressi.")
        with world.db.transaction() as s:
            assert current_limits(s, world.settings).risk_per_trade_pct == 0.5

        [limits] = await h.send("/risk")
        assert "rischio per trade %: 0,5 ✏️ · 1 · 2" in limits
        assert await h.send("/risk risk_per_trade_pct 0.5") == ["rischio per trade % è già 0,5."]

        for bad in ("3", "-1", "0", "1e1", "abc"):
            [refused] = await h.send(f"/risk risk_per_trade_pct {bad}")
            assert refused.startswith("Valore non accettato per rischio per trade %"), bad
            assert "non oltre 2" in refused
        [refused] = await h.send("/risk max_open_positions 2.5")
        assert "serve un numero intero" in refused
        assert await h.send("/risk nonsense 1") == [
            "Limite sconosciuto: nonsense. Vedi /risk per le chiavi."
        ]
        assert (await h.send("/risk risk_per_trade_pct"))[0].startswith("Uso: /risk")
        with world.db.transaction() as s:
            assert current_limits(s, world.settings).risk_per_trade_pct == 0.5
        assert len(commands(world)) == 1  # the refused values never became commands

    run(world, scenario)


def test_a_strategy_goes_off_at_once_and_on_after_a_confirmation(world: World) -> None:
    def enabled() -> bool:
        with world.db.transaction() as s:
            return strategy_enabled(s, world.settings, "trend")

    async def scenario(h: Harness) -> None:
        [listing] = await h.send("/strategies")
        assert "🟢 trend" in listing
        said = await h.tap(h.button("spegni"))
        assert said[0].startswith("⚪️ trend spenta")
        assert "⚪️ trend · cambiata da Telegram" in said[1]
        assert not enabled()

        said = await h.tap(h.button("accendi"))
        assert said == [
            "Accendo trend? I suoi segnali potranno aprire nuove posizioni.\n"
            "Conferma entro 60 secondi."
        ]
        assert not enabled()
        [done] = await h.tap(h.button("Conferma"))
        assert done.endswith("🟢 trend accesa: i suoi segnali possono aprire posizioni.")
        assert enabled()

    run(world, scenario)


def test_a_strategy_button_from_an_older_list_is_refreshed(world: World) -> None:
    async def scenario(h: Harness) -> None:
        await h.send("/strategies")
        message = h.telegram.last_message()
        stale = "st:0:0:deadbeef"
        message["reply_markup"] = {
            "inline_keyboard": [[{"text": "🟢 old: spegni", "callback_data": stale}]]
        }
        said = await h.tap(stale)
        assert said[0] == "L'elenco è cambiato: rimando le strategie aggiornate."
        with world.db.transaction() as s:
            assert strategy_enabled(s, world.settings, "trend")

    run(world, scenario)


# ====================================================================== cancel and mode


def test_cancel_reaches_the_engine_only_for_an_entry(world: World) -> None:
    position_id = world.open_position()
    [stop] = world.orders(position_id, OrderRole.STOP_LOSS)
    [entry] = world.orders(position_id, OrderRole.ENTRY)
    waiting = world.prepare_entry(symbol=ETH, quantity="0.1", limit="3015", stop="2900")
    [intent] = world.orders(waiting, OrderRole.ENTRY)

    async def scenario(h: Harness) -> None:
        [refused] = await h.send(f"/cancel {stop.id}")
        assert refused.startswith(f"L'ordine {stop.id} protegge o chiude la posizione")
        assert await h.send(f"/cancel {entry.id}") == [
            f"L'ordine {entry.id} è già concluso (filled)."
        ]
        assert await h.send("/cancel 999999") == [
            "Ordine 999999 non trovato in modalità paper. Vedi /orders."
        ]
        assert await h.send("/cancel 123456789") == [
            "Ordine 123456789 non trovato in modalità paper. Vedi /orders."
        ]
        assert (await h.send("/cancel 1234567890"))[0].startswith("Uso: /cancel")
        assert await h.send("/cancel abc") == ["Uso: /cancel NUMERO (il numero è in /orders)"]
        assert commands(world) == []

        assert await h.send(f"/cancel #{intent.id}") == ["⏳ Inviato all'engine…"]
        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome == f"Ordine {intent.id} (ETH/USDC) cancellato."
        assert world.position(waiting).status is PositionStatus.CLOSED

    run(world, scenario)


def test_mode_changes_through_the_engine(world: World) -> None:
    async def scenario(h: Harness) -> None:
        assert await h.send("/mode paper") == ["La modalità è già paper."]
        assert await h.send("/mode mars") == ["Uso: /mode paper|testnet|live"]
        assert commands(world) == []

        assert await h.send("/mode testnet") == ["⏳ Inviato all'engine…"]
        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome.startswith("Modalità cambiata: paper → testnet.")
        with world.db.transaction() as s:
            assert system_state(s).mode is Mode.TESTNET

    run(world, scenario)


def test_live_takes_two_confirmations_and_the_engine_checks_it(world: World) -> None:
    checked: list[Mode] = []
    world.commands.check_mode = checked.append

    async def scenario(h: Harness) -> None:
        [question] = await h.send("/mode live")
        assert question.startswith("🔴 Passare da paper a LIVE?")
        assert "denaro reale" in question and "IP del server" in question
        command = last_command(world)
        assert (command.status, command.args) == (
            CommandStatus.PENDING_CONFIRMATION,
            {"target": "live", "confirmations": 2},
        )

        [second] = await h.tap(h.button("Conferma"))
        assert "🔴 Seconda conferma: il bot userà denaro reale" in second
        assert last_command(world).status is CommandStatus.PENDING_CONFIRMATION
        assert checked == []

        [queued] = await h.tap(h.button("Sì, confermo"))
        assert queued.endswith("⏳ Confermato: in attesa dell'engine…")
        world.commands.run()
        [outcome] = await h.advance(2)
        assert outcome.startswith("Modalità cambiata: paper → live.")
        assert "Capitale assegnato al bot in live: 0 USDC" in outcome
        assert checked == [Mode.LIVE]
        with world.db.transaction() as s:
            assert system_state(s).mode is Mode.LIVE

    run(world, scenario)


def test_live_cancelled_at_the_second_confirmation_changes_nothing(world: World) -> None:
    async def scenario(h: Harness) -> None:
        await h.send("/mode live")
        await h.tap(h.button("Conferma"))
        [cancelled] = await h.tap(h.button("Annulla"))
        assert cancelled.endswith("✖️ Annullato.")
        assert last_command(world).status is CommandStatus.CANCELLED
        world.commands.run()
        with world.db.transaction() as s:
            assert system_state(s).mode is Mode.PAPER

    run(world, scenario)


def test_mode_is_refused_while_something_is_open(world: World) -> None:
    world.open_position()

    async def scenario(h: Harness) -> None:
        [refused] = await h.send("/mode testnet")
        assert refused.startswith("In modalità paper ci sono ancora 1 posizioni e 2 ordini")
        [live] = await h.send("/mode live")  # no confirmation asked: it could not pass
        assert live == refused
        assert commands(world) == []

    run(world, scenario)


# ====================================================================== backtest


def test_a_backtest_answers_with_the_report_and_the_chart(world: World) -> None:
    async def scenario(h: Harness) -> None:
        h.backtests.seconds = 90  # minutes of CPU in its own process: the bot answers meanwhile
        args = ["trend", "BTC", "4h", "6m"]
        assert await h.send("/backtest trend BTC 4h 6m") == [texts.backtest_started(args)]
        [status] = await h.send("/status")
        assert status.startswith("PAPER · stato")  # answered while the backtest runs
        assert await h.advance(90) == ["Backtest trend [4h]\nROI +12,3%"]
        assert h.backtests.calls == [args]
        assert h.telegram.photos == [(texts.backtest_caption(args), b"PNG")]

    run(world, scenario)


def test_one_backtest_at_a_time(world: World) -> None:
    async def scenario(h: Harness) -> None:
        h.backtests.seconds = 60
        await h.send("/backtest rotation tutti 1d 2y")
        assert await h.send("/backtest trend BTC 4h 6m") == [texts.backtest_busy()]
        await h.advance(60)
        [started] = await h.send("/backtest trend BTC 4h 6m")
        assert started.startswith("⏳ Backtest trend BTC 4h 6m")
        await h.advance(60)
        assert len(h.backtests.calls) == 2

    run(world, scenario)


def test_a_backtest_needs_four_plain_arguments(world: World) -> None:
    async def scenario(h: Harness) -> None:
        for text in (
            "/backtest",
            "/backtest trend BTC 4h",
            "/backtest trend BTC 4h 6m extra",
            "/backtest trend BTC;ls 4h 6m",
            "/backtest ../trend BTC 4h 6m",
            "/backtest trend BTC 4h --update",
        ):
            assert await h.send(text) == [texts.backtest_usage()], text
        assert h.backtests.calls == []

    run(world, scenario)


@pytest.mark.parametrize(
    ("outcome", "answer"),
    [
        (
            Outcome(ok=False, refused="periodo troppo corto: almeno 7 giorni"),
            "Backtest non eseguito: periodo troppo corto: almeno 7 giorni",
        ),
        (Outcome(ok=False), texts.backtest_failed()),
        (Outcome(ok=False, timed_out=True), texts.backtest_timeout(10)),
    ],
)
def test_a_backtest_without_a_report_says_why(world: World, outcome: Outcome, answer: str) -> None:
    async def scenario(h: Harness) -> None:
        h.backtests.outcome = outcome
        assert (await h.send("/backtest trend BTC 4h 3d"))[1:] == [answer]
        assert h.telegram.photos == []

    run(world, scenario)
