"""Telegram message texts (Italian, short, readable on a phone).

Notifications and the outcomes of commands live here; the replies of the bot to its
commands are in ``ksb.telegram_bot.texts``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from ksb.core.enums import CloseReason, Mode
from ksb.core.numbers import canonical_str

ROME = ZoneInfo("Europe/Rome")

CLOSE_REASON_TEXT = {
    CloseReason.STOP_LOSS: "stop loss",
    CloseReason.TAKE_PROFIT: "take profit",
    CloseReason.TRAILING_STOP: "trailing stop",
    CloseReason.SIGNAL: "segnale di uscita",
    CloseReason.MANUAL: "chiusura manuale",
    CloseReason.KILL_SWITCH: "kill switch",
    CloseReason.NOT_FILLED: "ingresso non eseguito",
    CloseReason.PROTECTION_FAILED: "stop non piazzabile",
    CloseReason.RECONCILIATION: "riconciliazione",
}


REJECT_REASON_TEXT = {
    "insufficient_balance": "saldo insufficiente",
    "would_trigger_immediately": "lo stop scatterebbe subito",
    "would_match_immediately": "il target è già stato raggiunto",
    "filter": "quantità o prezzo fuori dai limiti del simbolo",
    "rate_limit": "troppe richieste all'exchange",
    "auth": "chiave API rifiutata",
    "clock": "orologio non allineato con l'exchange",
    "other": "rifiuto dell'exchange",
}


def reject_reason(reason: str | None) -> str:
    """Italian text for a ``RejectReason`` value."""
    return REJECT_REASON_TEXT.get(reason or "other", REJECT_REASON_TEXT["other"])


def num(value: Decimal, places: int | None = None) -> str:
    """Italian number format: 90.012,5 (thousands with dots, decimal comma)."""
    if places is not None:
        value = value.quantize(Decimal(1).scaleb(-places))
    text = canonical_str(value) if places is None else format(value, "f")
    sign = "-" if text.startswith("-") else ""
    text = text.lstrip("-")
    integer, _, fraction = text.partition(".")
    groups: list[str] = []
    while len(integer) > 3:
        groups.insert(0, integer[-3:])
        integer = integer[:-3]
    groups.insert(0, integer)
    result = ".".join(groups)
    return f"{sign}{result},{fraction}" if fraction else f"{sign}{result}"


def price(value: Decimal) -> str:
    """A price with the decimals that matter: 46.323,53 · 2,4512 · 0,00001234."""
    places = 2 if value >= 100 else 4 if value >= 1 else 8
    return num(value, places)


def money(value: Decimal, quote: str) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{num(value, 2)} {quote}"


def tag(mode: Mode) -> str:
    return {Mode.PAPER: "PAPER", Mode.TESTNET: "TESTNET", Mode.LIVE: "LIVE"}[mode]


def local_time(moment: datetime) -> str:
    return moment.astimezone(ROME).strftime("%d/%m %H:%M")


def entry_opened(
    mode: Mode,
    symbol: str,
    strategy: str,
    quantity: Decimal,
    price: Decimal,
    stop: Decimal,
    take_profit: Decimal | None,
    risk: Decimal,
    quote: str,
) -> str:
    target = f" · target {num(take_profit)}" if take_profit is not None else ""
    return (
        f"{tag(mode)} · ✅ Ingresso {symbol} ({strategy})\n"
        f"{num(quantity)} @ {num(price)} · stop {num(stop)}{target}\n"
        f"Rischio {money(risk, quote).lstrip('+')}"
    )


def signal_rejected(mode: Mode, symbol: str, strategy: str, reason: str) -> str:
    return f"{tag(mode)} · Segnale {symbol} ({strategy}) scartato: {reason}."


def signal_failed(mode: Mode, symbol: str, strategy: str, *, close: bool) -> str:
    what = "di chiusura " if close else ""
    after = (
        "La posizione resta aperta con il suo stop: chiudila a mano se serve."
        if close
        else "Nessun ordine inviato."
    )
    return (
        f"{tag(mode)} · ⚠️ Segnale {what}{symbol} ({strategy}) non elaborato per un errore "
        f"interno. {after} Dettagli nei log."
    )


def execution_failed(mode: Mode, symbol: str, strategy: str) -> str:
    return (
        f"{tag(mode)} · 🛑 {symbol} ({strategy}): errore interno durante l'esecuzione del "
        f"segnale, l'ordine potrebbe essere partito. Avvio subito la riconciliazione."
    )


def slot_conflict(mode: Mode, symbol: str, strategy: str) -> str:
    return (
        f"{tag(mode)} · 🛑 {symbol} ({strategy}): il database ha bloccato un secondo ingresso "
        f"sullo stesso slot. Non dovrebbe mai succedere: controlla che giri un solo engine."
    )


def entry_not_filled(mode: Mode, symbol: str, strategy: str) -> str:
    return f"{tag(mode)} · Ingresso {symbol} ({strategy}) non eseguito: prezzo oltre il limite."


def entry_cancelled(mode: Mode, symbol: str, strategy: str, detail: str) -> str:
    return f"{tag(mode)} · Ingresso {symbol} ({strategy}) annullato prima dell'invio: {detail}."


def order_rejected(mode: Mode, symbol: str, what: str, detail: str) -> str:
    return f"{tag(mode)} · ⚠️ {what} {symbol} rifiutato dall'exchange: {detail}"


def position_closed(
    mode: Mode, symbol: str, strategy: str, reason: CloseReason, pnl: Decimal, quote: str
) -> str:
    return (
        f"{tag(mode)} · Chiusa {symbol} ({strategy}): {CLOSE_REASON_TEXT[reason]}\n"
        f"PnL {money(pnl, quote)}"
    )


def protection_failed(mode: Mode, symbol: str, detail: str) -> str:
    return f"{tag(mode)} · 🛑 {symbol}: stop non piazzato ({detail}). Uscita a mercato in corso."


def unprotected(mode: Mode, symbol: str, detail: str) -> str:
    return f"{tag(mode)} · 🛑 {symbol}: posizione SENZA stop confermato ({detail}). Riprovo."


def order_unknown(mode: Mode, symbol: str, client_order_id: str) -> str:
    return (
        f"{tag(mode)} · ⚠️ {symbol}: esito dell'ordine {client_order_id} sconosciuto. "
        "Simbolo bloccato finché non lo ritrovo."
    )


def close_failed(mode: Mode, symbol: str, detail: str) -> str:
    return f"{tag(mode)} · 🛑 {symbol}: chiusura non riuscita. {detail}"


def needs_attention(mode: Mode, symbol: str, detail: str) -> str:
    return f"{tag(mode)} · 🛑 {symbol}: serve il tuo intervento. {detail}"


def unknown_entry(
    mode: Mode, symbol: str, client_order_id: str, *, cancelled: bool, filled: Decimal
) -> str:
    done = (
        "l'ho cancellato"
        if cancelled
        else "non riesco a cancellarlo, ci riprovo; intanto il simbolo è bloccato"
    )
    text = (
        f"{tag(mode)} · 🛑 {symbol}: sull'exchange c'era un ingresso del bot assente dal "
        f"database ({client_order_id}): {done}. Il database potrebbe aver perso dati: controlla."
    )
    if filled > 0:
        text += f" Era già eseguito per {num(filled)}: quelle monete non sono in nessuna posizione."
    return text


def unknown_order(mode: Mode, symbol: str, client_order_id: str) -> str:
    return (
        f"{tag(mode)} · 🛑 {symbol}: sull'exchange c'è un ordine del bot assente dal database "
        f"({client_order_id}). Lo lascio dov'è, perché potrebbe proteggere delle monete, e blocco "
        f"i nuovi ingressi su {symbol}. Controllalo e, se non serve, cancellalo dall'app."
    )


def stray_order(mode: Mode, symbol: str, client_order_id: str, filled: Decimal) -> str:
    text = (
        f"{tag(mode)} · ⚠️ {symbol}: l'ordine {client_order_id}, chiuso per il bot, era ancora "
        "aperto sull'exchange: l'ho cancellato."
    )
    if filled > 0:
        text += f" Era già eseguito per {num(filled)}: controlla il saldo."
    return text


def missing_risk_decision(mode: Mode, symbol: str, position_id: int) -> str:
    return (
        f"{tag(mode)} · 🛑 {symbol}: la posizione {position_id} non ha una decisione del Risk "
        "Manager registrata. Nuovi ingressi bloccati su questo simbolo: controlla."
    )


HALT_KINDS = {
    "daily": "perdita su 24 ore",
    "weekly": "perdita su 7 giorni",
    "drawdown": "drawdown dal massimo",
    "drawdown_near_floor": "drawdown a meno di mezzo trade dal limite",
}


def kill_switch(mode: Mode, what: str, loss_pct: Decimal, until: datetime | None) -> str:
    end = f" fino al {local_time(until)}" if until is not None else ": sblocco solo manuale"
    return (
        f"{tag(mode)} · 🛑 KILL SWITCH ({what}, -{num(loss_pct, 2)}%). "
        f"Nuovi ingressi bloccati{end}. Le posizioni restano protette dai loro stop."
    )


def circuit_breaker(mode: Mode, errors: int, minutes: int) -> str:
    return (
        f"{tag(mode)} · ⚠️ {errors} errori consecutivi dall'exchange: "
        f"niente nuovi ingressi per {minutes} minuti."
    )


def exchange_banned(mode: Mode, minutes: int) -> str:
    return (
        f"{tag(mode)} · 🛑 L'exchange ha bloccato le richieste del bot (troppe richieste): "
        f"niente nuovi ingressi per almeno {minutes} minuti."
    )


STEP_NAMES = {
    "rules": "regole dei simboli",
    "reconcile": "riconciliazione",
    "strategies": "calcolo dei segnali delle strategie",
    "signals": "elaborazione dei segnali",
    "orders": "controllo degli ordini",
    "equity": "calcolo dell'equity",
    "alerts": "allarmi",
    "heartbeat": "segnale di vita",
    "commands": "comandi da Telegram",
}


def engine_error(mode: Mode, step: str, *, entries_held: bool) -> str:
    after = (
        " Nuovi ingressi sospesi finché la riconciliazione non conferma lo stato."
        if entries_held
        else ""
    )
    return (
        f"{tag(mode)} · 🛑 Errore interno dell'engine ({STEP_NAMES.get(step, step)}).{after} "
        "Dettagli nei log."
    )


def strategy_entries_dropped(mode: Mode, strategy: str, timeframe: str, close: str) -> str:
    return (
        f"{tag(mode)} · ⚠️ Strategia {strategy} ({timeframe}): nessun nuovo ingresso dalla barra "
        f"chiusa alle {close}, calcolata troppo tardi (dati dell'exchange in ritardo o engine "
        "occupato: dettagli nei log). Le uscite delle posizioni aperte si calcolano lo stesso."
    )


def strategy_failed(mode: Mode, strategy: str) -> str:
    return (
        f"{tag(mode)} · 🛑 Strategia {strategy}: errore interno nel calcolo dei segnali, riprovo "
        "(dettagli nei log). Gli stop delle posizioni aperte restano sull'exchange."
    )


def strategy_signal_invalid(mode: Mode, strategy: str, symbol: str) -> str:
    return (
        f"{tag(mode)} · ⚠️ Strategia {strategy}: segnale su {symbol} non valido, non inviato "
        "(controlla i parametri della strategia; dettagli nei log)."
    )


def reconcile_incomplete(mode: Mode, minutes: int, problems: list[str]) -> str:
    detail = f" {problems[0]}." if problems else ""
    return (
        f"{tag(mode)} · ⚠️ Riconciliazione incompleta da {minutes} minuti: nuovi ingressi "
        f"bloccati.{detail}"
    )


def startup_refused(mode: Mode, reason: str) -> str:
    return f"{tag(mode)} · 🛑 Engine non avviato: {reason}."


def key_unverified(mode: Mode, error: str) -> str:
    return (
        f"{tag(mode)} · ⚠️ Non ho potuto verificare i permessi della chiave API ({error}): "
        "l'engine parte lo stesso, li ricontrollo al prossimo avvio."
    )


def engine_silent(mode: Mode, seconds: int) -> str:
    return f"{tag(mode)} · ⚠️ L'engine non dà segni di vita da {seconds} secondi."


def engine_back(mode: Mode) -> str:
    return f"{tag(mode)} · ✅ L'engine è di nuovo attivo."


def bot_silent(mode: Mode, seconds: int) -> str:
    return (
        f"{tag(mode)} · ⚠️ Il bot Telegram non dà segni di vita da {seconds} secondi: "
        "comandi e notifiche non passano. Gli allarmi del guardian arrivano lo stesso."
    )


def bot_back(mode: Mode) -> str:
    return f"{tag(mode)} · ✅ Il bot Telegram è di nuovo attivo."


def guardian_blind(mode: Mode, seconds: int) -> str:
    return (
        f"{tag(mode)} · ⚠️ Il guardian non riesce a valutare le posizioni da {seconds} secondi: "
        "i limiti di perdita non vengono controllati in modo indipendente."
    )


def guardian_error(mode: Mode) -> str:
    return (
        f"{tag(mode)} · 🛑 Errore interno del guardian: i limiti di perdita non vengono "
        "controllati in modo indipendente. Dettagli nei log."
    )


def database_down(mode: Mode, seconds: int) -> str:
    return (
        f"{tag(mode)} · 🛑 Database irraggiungibile da {seconds} secondi: "
        "ingressi cancellati, le posizioni restano protette dagli stop."
    )


def database_down_at_start(process: str, seconds: int) -> str:
    return (
        f"🛑 Il {process} non riesce a partire: database irraggiungibile da {seconds} secondi. "
        "Riprovo finché non torna."
    )


def database_back(mode: Mode, seconds: int) -> str:
    return f"{tag(mode)} · ✅ Database di nuovo raggiungibile, dopo {seconds} secondi."


# ---------------------------------------------------------------------- commands (Telegram)

CLOSE_OUTCOME_TEXT = {
    "closed": "chiusa",
    "settling": "venduta, attendo le ultime esecuzioni dall'exchange",
    "already_closed": "era già chiusa",
    "closing": "chiusura già in corso",
    "busy": "ingresso ancora in corso: riprova tra poco",
    "needs_attention": "va controllata a mano: non la tocco",
    "failed": "vendita non riuscita, resta aperta con il suo stop",
    "unknown": "esito della vendita sconosciuto: lo verifico e ti avviso",
    "error": "errore interno: la verifico con la riconciliazione",
}


def signal_received(
    mode: Mode, symbol: str, strategy: str, action: str, timeframe: str, source: str
) -> str:
    what = "Acquisto" if action == "buy" else "Chiusura" if action == "close" else action
    return f"{tag(mode)} · 📩 Segnale: {what} {symbol} ({strategy}, {timeframe}) da {source}"


def closes_done(lines: list[str], *, entries_allowed: bool, all_positions: bool) -> str:
    text = "\n".join(f"• {line}" for line in lines)
    if all_positions and entries_allowed:
        text += "\nI nuovi ingressi restano consentiti: /pause per fermarli."
    return text


def resumed(lifted: list[str], restarted: list[str], still: list[str]) -> str:
    text = "▶️ Tolto: " + ", ".join(lifted) + "."
    if restarted:
        text += " Ripartono dall'equity attuale: " + ", ".join(restarted) + "."
    if still:
        text += " Resta attivo: " + ", ".join(still) + "."
    else:
        text += " Nuovi ingressi di nuovo consentiti."
    return text
