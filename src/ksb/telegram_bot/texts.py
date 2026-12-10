"""Replies of the bot to its commands: Italian, plain text, short enough for a phone."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from ksb.core.enums import Mode, PositionStatus
from ksb.observability.messages import local_time, money, num, price, tag

if TYPE_CHECKING:
    from ksb.telegram_bot.actions import (
        BalanceView,
        Blocks,
        LimitView,
        OrderView,
        PnlView,
        PositionView,
        StatusView,
        StrategyView,
    )

HELP = """Comandi
/status: stato del sistema
/balance: capitale e saldi
/positions: posizioni aperte
/orders: ordini aperti (con il numero per /cancel)
/pnl [oggi|settimana|mese]: risultati
/strategies: strategie on/off
/risk: limiti di rischio · /risk CHIAVE VALORE per cambiarne uno
/pause: ferma i nuovi ingressi
/resume: toglie pausa, kill switch o blocco per drawdown
/cancel NUMERO: annulla un ordine d'ingresso
/close SIMBOLO: chiude le posizioni su un simbolo (es. /close BTC)
/closeall: chiude tutte le posizioni
/mode paper|testnet|live: cambia modalità
/backtest STRATEGIA SIMBOLO TIMEFRAME PERIODO: backtest con i parametri attuali \
(es. /backtest rotation tutti 1d 2y)

Le uscite sono sempre consentite, anche in pausa o con il kill switch."""

LIMIT_NAMES = {
    "risk_per_trade_pct": "rischio per trade %",
    "max_open_risk_pct": "rischio aperto max %",
    "max_open_positions": "posizioni aperte max",
    "max_notional_pct": "esposizione per trade max %",
    "max_asset_exposure_pct": "esposizione per asset max %",
    "daily_loss_limit_pct": "kill switch 24 ore %",
    "weekly_loss_limit_pct": "kill switch 7 giorni %",
    "max_drawdown_pct": "drawdown max %",
    "max_entry_slippage_pct": "slittamento ingresso max %",
}

STATUS_ICON = {"running": "✅", "degraded": "⚠️", "reconciling": "🔄", "stopped": "⏹"}

POSITION_STATUS = {
    PositionStatus.OPENING: "ingresso in corso",
    PositionStatus.CLOSING: "chiusura in corso",
    PositionStatus.NEEDS_ATTENTION: "⚠️ da controllare",
}

ROLE_NAMES = {
    "entry": "ingresso",
    "exit": "uscita",
    "stop_loss": "stop",
    "take_profit": "target",
}

PERIOD_TITLES = {"oggi": "oggi", "settimana": "questa settimana", "mese": "questo mese"}


# ---------------------------------------------------------------------- general


def start(mode: Mode) -> str:
    return f"🤖 Kalarz Signals BOT · {tag(mode)}\n\n{HELP}"


def stale(seconds: int) -> str:
    return (
        f"Comando ignorato: arrivato con {seconds} secondi di ritardo (bot fermo o rete). "
        "Se serve ancora, ridammelo."
    )


def usage(text: str) -> str:
    return f"Uso: {text}"


def error() -> str:
    # Not "not executed": the error may come after the command reached the engine.
    return (
        "⚠️ Errore interno, dettagli nei log. Prima di ridare il comando controlla "
        "/status, /positions e /orders: potrebbe essere stato eseguito."
    )


def database_down() -> str:
    return "⚠️ Database non raggiungibile: comando non eseguito. Riprova tra poco."


def backtest_usage() -> str:
    return usage(
        "/backtest STRATEGIA SIMBOLO TIMEFRAME PERIODO, es. /backtest rotation tutti 1d 2y "
        "oppure /backtest trend BTC 4h 6m. Periodo: 30d, 12w, 6m, 2y."
    )


def backtest_started(args: list[str]) -> str:
    return (
        f"⏳ Backtest {' '.join(args)}: aggiorno le candele e simulo, può volerci qualche "
        "minuto. Gli altri comandi restano disponibili."
    )


def backtest_busy() -> str:
    return "⏳ C'è già un backtest in corso: aspetta il suo risultato."


def backtest_caption(args: list[str]) -> str:
    return f"Equity e drawdown · {' '.join(args)}"


def backtest_refused(reason: str) -> str:
    return f"Backtest non eseguito: {reason}"


def backtest_failed() -> str:
    return "⚠️ Backtest non riuscito per un errore interno: dettagli nei log."


def backtest_timeout(minutes: int) -> str:
    return (
        f"⏱ Backtest interrotto dopo {minutes} minuti. Se lo storico delle candele non è "
        "mai stato scaricato, sul server lancia prima: ksb data download"
    )


def unknown_command() -> str:
    return "Comando sconosciuto: /help per l'elenco."


# ---------------------------------------------------------------------- views


def blocks_line(blocks: Blocks) -> str:
    parts: list[str] = []
    if blocks.locked:
        parts.append(f"🔒 bloccati per drawdown ({blocks.lock_reason or 'limite superato'})")
    if blocks.halted_until is not None:
        reason = f", {blocks.halt_reason}" if blocks.halt_reason else ""
        parts.append(f"🛑 kill switch fino al {local_time(blocks.halted_until)}{reason}")
    if blocks.paused:
        since = f" dal {local_time(blocks.paused_at)}" if blocks.paused_at else ""
        parts.append(f"⏸ in pausa{since}")
    if not parts:
        return "Ingressi: ✅ consentiti"
    return "Ingressi: " + " · ".join(parts)


def status(view: StatusView, quote: str) -> str:
    lines = [f"{tag(view.mode)} · stato", blocks_line(view.blocks)]
    if view.processes:
        lines.append(
            "Processi: "
            + " · ".join(
                f"{p.component} {STATUS_ICON.get(p.status, '❔')} {_ago(p.age_seconds)}"
                for p in view.processes
            )
        )
    else:
        lines.append("Processi: nessuno ha mai dato segni di vita")
    engine = view.engine
    if engine:
        exchange = "✅ raggiungibile" if engine.get("exchange_ok") else "⚠️ errori ripetuti"
        reconciled = "✅" if engine.get("reconciled") else "⏳ in corso"
        lines.append(f"Exchange: {exchange} · riconciliazione {reconciled}")
        blocked = engine.get("blocked_symbols") or []
        if blocked:
            lines.append("Simboli bloccati: " + ", ".join(str(s) for s in blocked))
    else:
        lines.append(f"Exchange: nessun dato dall'engine in {view.mode.value}")
    if view.equity is not None and view.equity_at is not None:
        drawdown = f" · drawdown {num(view.drawdown_pct or Decimal(0), 2)}%"
        lines.append(
            f"Equity {num(view.equity, 2)} {quote} ({local_time(view.equity_at)}){drawdown}"
        )
    lines.append(f"Posizioni {view.positions} · ordini aperti {view.open_orders}")
    return "\n".join(lines)


def balance(view: BalanceView, quote: str) -> str:
    capital = view.capital
    lines = [
        f"{tag(view.mode)} · capitale del bot",
        f"Assegnato {num(capital.allocated, 2)} {quote}",
        f"Realizzato {money(capital.realized, quote)}",
        f"Liquidità del bot {num(capital.cash, 2)} {quote}",
    ]
    if view.equity is not None and view.equity_at is not None:
        lines.append(f"Equity {num(view.equity, 2)} {quote} ({local_time(view.equity_at)})")
    if view.balances:
        when = f" ({local_time(view.balances_at)})" if view.balances_at else ""
        lines.append(f"\nSaldi del conto{when}")
        for asset, (free, locked) in sorted(view.balances.items()):
            held = f" + {num(locked)} impegnati" if locked > 0 else ""
            lines.append(f"{asset}: {num(free)}{held}")
        if view.mode is not Mode.PAPER:
            lines.append("Il conto non è dedicato: il bot usa solo il suo capitale.")
    else:
        lines.append("\nSaldi del conto: ancora nessuna lettura dall'engine.")
    return "\n".join(lines)


def positions(mode: Mode, rows: list[PositionView], quotes: dict[str, Decimal], quote: str) -> str:
    if not rows:
        return f"{tag(mode)} · nessuna posizione aperta."
    lines = [f"{tag(mode)} · posizioni ({len(rows)})"]
    for p in rows:
        lines.append("")
        state = POSITION_STATUS.get(p.status)
        head = f"#{p.id} {p.symbol} ({p.strategy})" + (f" · {state}" if state else "")
        lines.append(head)
        if p.quantity > 0 and p.avg_entry_price is not None:
            lines.append(f"{num(p.quantity)} @ {price(p.avg_entry_price)}")
            bid = quotes.get(p.symbol)
            if bid is not None:
                value = p.quantity * bid
                pnl = value - p.cost_basis
                pct = pnl * 100 / p.cost_basis if p.cost_basis > 0 else Decimal(0)
                lines.append(f"Ora {price(bid)} · {money(pnl, quote)} ({_signed_pct(pct)})")
        protection: list[str] = []
        if p.stop_loss is not None:
            protection.append(f"stop {price(p.stop_loss)}")
        if p.take_profit is not None:
            protection.append(f"target {price(p.take_profit)}")
        if p.trailing_stop_pct is not None:
            protection.append(f"trailing {num(p.trailing_stop_pct)}%")
        if protection:
            lines.append(" · ".join(protection))
    if not quotes:
        lines.append("\nPrezzi attuali non disponibili.")
    return "\n".join(lines)


def orders(mode: Mode, rows: list[OrderView]) -> str:
    if not rows:
        return f"{tag(mode)} · nessun ordine aperto."
    lines = [f"{tag(mode)} · ordini aperti ({len(rows)})"]
    for o in rows:
        role = ROLE_NAMES.get(o.role, o.role)
        side = "acquisto" if o.side == "buy" else "vendita"
        levels: list[str] = []
        if o.stop_price is not None:
            levels.append(f"attivazione {price(o.stop_price)}")
        if o.price is not None:
            levels.append(f"limite {price(o.price)}")
        filled = f" · eseguito {num(o.filled)}" if o.filled > 0 else ""
        lines.append(
            f"#{o.id} {o.symbol} {role} ({side}) {num(o.quantity)}"
            + (" · " + " · ".join(levels) if levels else "")
            + f"{filled} · {o.status}"
        )
    lines.append(
        "\n/cancel NUMERO annulla un ingresso. Stop e target non si annullano da soli: "
        "/close chiude la posizione a mercato."
    )
    return "\n".join(lines)


def pnl(view: PnlView, quote: str) -> str:
    title = PERIOD_TITLES.get(view.period, view.period)
    lines = [f"{tag(view.mode)} · PnL {title} (dal {local_time(view.since)})"]
    if view.trades:
        lines.append(
            f"Realizzato {money(view.realized, quote)} · {view.trades} trade "
            f"({view.wins} in utile, {view.losses} in perdita)"
        )
    else:
        lines.append("Nessun trade chiuso.")
    if view.change is not None:
        pct = f" ({_signed_pct(view.change_pct)})" if view.change_pct is not None else ""
        lines.append(f"Equity {money(view.change, quote)}{pct}, versamenti e prelievi esclusi")
    if view.equity is not None:
        lines.append(f"Equity attuale {num(view.equity, 2)} {quote}")
    return "\n".join(lines)


def pnl_usage() -> str:
    return usage("/pnl oppure /pnl oggi|settimana|mese")


def daily_report(
    mode: Mode,
    day: PnlView,
    blocks: Blocks,
    position_count: int,
    quote: str,
) -> str:
    lines = [f"{tag(mode)} · 📊 Report giornaliero"]
    if day.trades:
        lines.append(
            f"Ultime 24 ore: {money(day.realized, quote)} realizzati, {day.trades} trade "
            f"({day.wins}+ / {day.losses}-)"
        )
    else:
        lines.append("Ultime 24 ore: nessun trade chiuso.")
    if day.change is not None:
        pct = f" ({_signed_pct(day.change_pct)})" if day.change_pct is not None else ""
        lines.append(f"Variazione equity {money(day.change, quote)}{pct}, versamenti esclusi")
    if day.equity is not None:
        lines.append(f"Equity attuale {num(day.equity, 2)} {quote}")
    lines.append(f"Posizioni aperte {position_count}")
    lines.append(blocks_line(blocks))
    return "\n".join(lines)


# ---------------------------------------------------------------------- strategies


def strategies(rows: list[StrategyView]) -> str:
    if not rows:
        return "Nessuna strategia configurata nel file di configurazione."
    lines = ["Strategie (tocca per cambiare)"]
    for row in rows:
        changed = " · cambiata da Telegram" if row.changed else ""
        lines.append(f"{'🟢' if row.enabled else '⚪️'} {row.name}{changed}")
    lines.append("Spenta: niente nuovi ingressi, le posizioni aperte restano gestite.")
    return "\n".join(lines)


def strategy_switched(name: str, *, enabled: bool) -> str:
    if enabled:
        return f"🟢 {name} accesa: i suoi segnali possono aprire posizioni."
    return f"⚪️ {name} spenta: niente nuovi ingressi, le sue posizioni restano gestite."


def strategy_unknown(name: str) -> str:
    return f"La strategia {name} non è configurata."


def strategy_on_confirm(name: str) -> str:
    return f"Accendo {name}? I suoi segnali potranno aprire nuove posizioni."


def strategies_changed() -> str:
    return "L'elenco è cambiato: rimando le strategie aggiornate."


# ---------------------------------------------------------------------- risk


def limits(rows: list[LimitView]) -> str:
    lines = ["Limiti di rischio (valore · file · tetto)"]
    for row in rows:
        mark = " ✏️" if row.value != row.file_value else ""
        lines.append(
            f"{LIMIT_NAMES.get(row.key, row.key)}: {num(Decimal(row.value))}{mark} · "
            f"{num(Decimal(row.file_value))} · {num(Decimal(row.cap))}"
        )
    lines.append("")
    lines.append("Per cambiarne uno: /risk CHIAVE VALORE, es. /risk risk_per_trade_pct 0.5")
    lines.append("Chiavi: " + ", ".join(row.key for row in rows))
    lines.append("Il tetto è nel file sul server: da Telegram non si supera.")
    return "\n".join(lines)


def limit_unknown(key: str) -> str:
    return f"Limite sconosciuto: {key}. Vedi /risk per le chiavi."


def limit_invalid(key: str, cap: Decimal | int, *, integer: bool) -> str:
    kind = "un numero intero" if integer else "un numero (es. 0.5)"
    return (
        f"Valore non accettato per {LIMIT_NAMES.get(key, key)}: serve {kind} maggiore di 0 "
        f"e non oltre {num(Decimal(cap))}, il tetto nel file sul server."
    )


def risk_usage() -> str:
    return usage("/risk oppure /risk CHIAVE VALORE, es. /risk risk_per_trade_pct 0.5")


def limit_same(key: str, value: Decimal | int) -> str:
    return f"{LIMIT_NAMES.get(key, key)} è già {num(Decimal(value))}."


def limit_confirm(key: str, before: Decimal | int, after: Decimal | int) -> str:
    return (
        f"Cambio {LIMIT_NAMES.get(key, key)}: {num(Decimal(before))} → {num(Decimal(after))}?\n"
        "Vale per i prossimi ingressi."
    )


def limit_changed(key: str, before: Decimal | int, after: Decimal | int) -> str:
    return (
        f"✅ {LIMIT_NAMES.get(key, key)}: {num(Decimal(before))} → {num(Decimal(after))}. "
        "Vale dai prossimi ingressi."
    )


# ---------------------------------------------------------------------- pause and resume


def paused(*, already: datetime | None) -> str:
    if already is not None:
        return f"⏸ Già in pausa dal {local_time(already)}. /resume per riprendere."
    return (
        "⏸ In pausa: niente nuovi ingressi. Le posizioni aperte restano gestite con i loro "
        "stop. /resume per riprendere."
    )


def nothing_to_resume() -> str:
    return "Nessun blocco attivo: gli ingressi sono già consentiti."


def resume_confirm(blocks: Blocks) -> str:
    what: list[str] = []
    if blocks.paused:
        what.append("la pausa")
    if blocks.halted_until is not None:
        what.append(f"il kill switch ({blocks.halt_reason or 'limite di perdita'})")
    if blocks.locked:
        what.append(f"il blocco per drawdown ({blocks.lock_reason or 'limite superato'})")
    text = "Tolgo " + " e ".join(what) + "?"
    if blocks.halted_until is not None or blocks.locked:
        text += "\nI limiti superati ripartono dall'equity attuale."
    return text


def resume_second() -> str:
    return (
        "🔒 Seconda conferma. Il blocco per drawdown si toglie solo così: il massimo "
        "dell'equity riparte da adesso e il bot torna ad aprire posizioni. Sei sicuro?"
    )


def second_confirm(question: str) -> str:
    return f"{question}\n\n⚠️ Seconda conferma: sei sicuro?"


def unpaused(blocks: Blocks) -> str:
    if blocks.any:
        return "▶️ Pausa tolta, ma gli ingressi restano bloccati. " + blocks_line(blocks)
    return "▶️ Pausa tolta: nuovi ingressi di nuovo consentiti."


# ---------------------------------------------------------------------- closes, cancel, mode


def close_confirm(symbol: str, rows: list[PositionView]) -> str:
    detail = ", ".join(f"#{p.id} {num(p.quantity)}" for p in rows)
    return f"Chiudo a mercato {symbol} ({detail})?"


def close_none(mode: Mode, symbol: str) -> str:
    return f"{tag(mode)} · nessuna posizione del bot su {symbol}."


def closeall_confirm(mode: Mode, rows: list[PositionView]) -> str:
    symbols = ", ".join(sorted({p.symbol for p in rows}))
    return (
        f"{tag(mode)} · chiudo a mercato TUTTE le {len(rows)} posizioni ({symbols})?\n"
        "Non mette in pausa: /pause per fermare anche i nuovi ingressi."
    )


def closeall_none(mode: Mode) -> str:
    return f"{tag(mode)} · nessuna posizione del bot da chiudere."


def symbol_unknown(raw: str, symbols: list[str]) -> str:
    return f"Simbolo {raw} non riconosciuto. Paniere: {', '.join(symbols)}."


def close_usage() -> str:
    return usage("/close SIMBOLO, es. /close BTC")


def cancel_usage() -> str:
    return usage("/cancel NUMERO (il numero è in /orders)")


def cancel_unknown(order_id: int, mode: Mode) -> str:
    return f"Ordine {order_id} non trovato in modalità {mode.value}. Vedi /orders."


def cancel_not_entry(order_id: int, symbol: str) -> str:
    return (
        f"L'ordine {order_id} protegge o chiude la posizione su {symbol}: da solo non lo "
        f"annullo. Per uscire usa /close {symbol}."
    )


def cancel_finished(order_id: int, status: str) -> str:
    return f"L'ordine {order_id} è già concluso ({status})."


def mode_usage() -> str:
    return usage("/mode paper|testnet|live")


def mode_same(mode: Mode) -> str:
    return f"La modalità è già {mode.value}."


def mode_live_confirm(current: Mode) -> str:
    return (
        f"🔴 Passare da {current.value} a LIVE? Da quel momento il bot opera con denaro "
        "reale sul tuo conto Binance.\n"
        "Prima del cambio l'engine verifica che la chiave API possa solo leggere e fare "
        "trading spot, solo dall'IP del server, e che i simboli siano quotati: se qualcosa "
        "non va, la modalità resta questa."
    )


def mode_live_second() -> str:
    return (
        "🔴 Seconda conferma: il bot userà denaro reale, con il capitale che hai registrato "
        "per il live. Sei sicuro?"
    )


def mode_open_items(mode: Mode, positions: int, orders: int) -> str:
    return (
        f"In modalità {mode.value} ci sono ancora {positions} posizioni e {orders} ordini "
        "aperti: chiudili prima di cambiare modalità (/closeall)."
    )


# ---------------------------------------------------------------------- confirmations


def asked(text: str, seconds: int) -> str:
    return f"{text}\nConferma entro {seconds} secondi."


def confirm_label() -> str:
    return "✅ Conferma"


def second_label() -> str:
    return "✅ Sì, confermo ancora"


def cancel_label() -> str:
    return "✖️ Annulla"


def cancelled(text: str) -> str:
    return f"{text}\n✖️ Annullato."


def expired(text: str) -> str:
    return f"{text}\n⌛ Scaduto: nessuna azione. Ridai il comando se serve."


def used_short() -> str:
    return "Già gestito."


def not_yours() -> str:
    return "Questa conferma è per chi ha dato il comando."


def queued(text: str) -> str:
    return f"{text}\n⏳ Confermato: in attesa dell'engine…"


def sent_to_engine() -> str:
    return "⏳ Inviato all'engine…"


def engine_late() -> str:
    return (
        "⌛ L'engine non ha preso il comando entro 60 secondi (fermo o occupato): "
        "nessuna azione. Controlla /status e ridai il comando."
    )


def engine_slow() -> str:
    return "⏳ L'engine lo sta ancora eseguendo: ti scrivo l'esito appena arriva."


def follow_lost() -> str:
    return "⚠️ Esito non ancora disponibile dopo un'ora: controlla /positions e /orders."


def outcome(ok: bool, text: str) -> str:
    return text if ok else f"⚠️ {text}"


# ---------------------------------------------------------------------- helpers


def _ago(seconds: int) -> str:
    if seconds < 120:
        return f"{max(seconds, 0)} s fa"
    if seconds < 7200:
        return f"{seconds // 60} min fa"
    return f"{seconds // 3600} h fa"


def _signed_pct(value: Decimal | None) -> str:
    if value is None:
        return "—"
    sign = "+" if value > 0 else ""
    return f"{sign}{num(value, 2)}%"
