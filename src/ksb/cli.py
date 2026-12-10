"""Command line: the long-running processes and the operator's commands.

    ksb secrets set [NAME...] | import FILE   the encrypted secrets file
    ksb unlock                         decrypt the secrets into RAM for the processes
    ksb db upgrade                     create or migrate the schema (db init: the same)
    ksb db copy FILE                   copy everything from a SQLite file into the configured,
                                       empty database (moving to PostgreSQL)
    ksb engine | guardian | api        run a process until SIGTERM or Ctrl-C
    ksb telegram                       the Telegram bot, until SIGTERM or Ctrl-C
    ksb mode paper|testnet|live        change the mode (engine stopped, nothing open;
                                       live: pre-live checks and two typed confirmations)
    ksb capital show | deposit N | withdraw N
    ksb signal inject buy|close SYMBOL --strategy NAME [...]
    ksb status
    ksb data download [...]            historical bars for the backtests (no database needed)
    ksb walkforward [...]              walk-forward analysis of the strategies, with a report
    ksb backtest STRATEGY SYMBOL TIMEFRAME PERIOD   one backtest with the current parameters

Settings come from the YAML file (``--config``, else ``$KSB_CONFIG``, else
config/settings.yaml). Secrets come from the files written by ``ksb unlock`` when
``$KSB_UNLOCK_DIR`` is set: each process reads its own, and the long-running ones
wait for it (after a reboot, until someone unlocks). Without it, from environment
variables (development), except the keys of the real account.

Exit codes: 0 done, or stopped on request; 1 unexpected error; 2 refused: the
configuration, the command or the state must be fixed first, and starting
again as it is would not help.

The engine and the guardian follow the mode stored in the database. When it
changes, or when the process loses its lock, everything is dropped and built
again from scratch: wait for the lock, startup checks, reconciliation.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from types import FrameType
from typing import Protocol

from ksb.config.settings import Secrets, Settings, load_settings
from ksb.core.enums import Action, CapitalEventKind, EntryOrderType, Mode, SignalStatus, Timeframe
from ksb.core.timeutil import Clock, SystemClock
from ksb.db import migrate, transfer
from ksb.db.session import DATABASE_DOWN, Database, make_engine
from ksb.execution.adapters.base import ExchangeError
from ksb.guardian.service import DirectAlerts
from ksb.observability import messages
from ksb.observability.logging import configure_logging, get_logger
from ksb.runtime import admin, factory
from ksb.runtime.errors import LockLost, ModeChanged, StartupRefused
from ksb.runtime.locks import lock_for
from ksb.security import commands as secret_commands
from ksb.security.unlocked import load_secrets
from ksb.security.vault import SecretsError

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2
DEFAULT_CONFIG = "config/settings.yaml"
ACTOR = "cli"
DB_RETRY_SECONDS = 5.0
LOCK_LOST_PAUSE_SECONDS = 30.0
VERDICT_WAIT_SECONDS = 30.0
VERDICTS = {  # final statuses of a signal
    SignalStatus.PROCESSED: "eseguito",
    SignalStatus.REJECTED: "scartato",
    SignalStatus.ERROR: "errore durante l'esecuzione, vedi le notifiche",
}
NUMBER = re.compile(r"^\d{1,20}(\.\d{1,18})?$")  # no sign, no exponent: "1e5" is a typo here
WAITING = ("engine", "guardian", "telegram", "api")  # processes that wait for ksb unlock
LOCKED = ("engine", "guardian", "telegram")  # the processes that hold a lock on the database
UNLOCK_POLL_SECONDS = 2.0
UNLOCK_LOG_SECONDS = 600.0

log = get_logger("cli")


class Service(Protocol):
    def run(self) -> None: ...

    def stop(self) -> None: ...


# ====================================================================== processes


def wait_for_mode(
    db: Database,
    stopping: threading.Event,
    *,
    process: str,
    alerts: DirectAlerts | None = None,
    alert_after: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> Mode | None:
    """The mode in the database, waiting while it cannot be reached. None if asked to stop."""
    started = monotonic()
    alerted = False
    while not stopping.is_set():
        try:
            return factory.read_mode(db)
        except DATABASE_DOWN as exc:
            waited = monotonic() - started
            log.warning("database_unavailable", process=process, error=type(exc).__name__)
            due = alert_after is not None and waited >= alert_after
            if alerts is not None and due and not alerted:
                alerted = True
                if not alerts.send(messages.database_down_at_start(process, int(waited))):
                    log.error("database_down_alarm_not_delivered", process=process)
            stopping.wait(DB_RETRY_SECONDS)
    return None


def serve(
    db: Database,
    build: Callable[[Mode], Service],
    *,
    process: str,
    stopping: threading.Event,
    alerts: DirectAlerts | None = None,
    alert_after: float | None = None,
) -> int:
    """Run ``process`` in the mode of the database until SIGTERM or SIGINT."""
    current: list[Service] = []

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("stop_requested", process=process, signal=signum)
        stopping.set()
        for service in current:
            service.stop()

    previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        while not stopping.is_set():
            mode = wait_for_mode(
                db, stopping, process=process, alerts=alerts, alert_after=alert_after
            )
            if mode is None:
                break
            service = build(mode)
            current[:] = [service]
            if stopping.is_set():
                break
            try:
                service.run()
            except ModeChanged as exc:
                log.warning("restarting", process=process, reason=str(exc))
                continue
            except LockLost as exc:
                log.error("lock_lost", process=process, reason=str(exc))
                stopping.wait(LOCK_LOST_PAUSE_SECONDS)
                continue
            break
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    log.info("process_stopped", process=process)
    return EXIT_OK


def cmd_engine(args: argparse.Namespace, secrets: Secrets) -> int:
    settings = read_settings(args)
    db = factory.open_database(secrets)
    clock = SystemClock()

    def build(mode: Mode) -> Service:
        return factory.build_engine(
            db=db, settings=settings, secrets=secrets, mode=mode, clock=clock
        )

    return serve(db, build, process="engine", stopping=threading.Event())


def cmd_guardian(args: argparse.Namespace, secrets: Secrets) -> int:
    settings = read_settings(args)
    db = factory.open_database(secrets)
    clock = SystemClock()
    alerts = factory.direct_alerts(settings, secrets)

    def build(mode: Mode) -> Service:
        return factory.build_guardian(
            db=db, settings=settings, secrets=secrets, mode=mode, clock=clock, alerts=alerts
        )

    return serve(
        db,
        build,
        process="guardian",
        stopping=threading.Event(),
        alerts=alerts,
        alert_after=settings.guardian.db_timeout_seconds,
    )


def cmd_api(args: argparse.Namespace, secrets: Secrets) -> int:
    import uvicorn

    settings = read_settings(args)
    db = factory.open_database(secrets)
    app = factory.build_api(db=db, settings=settings, secrets=secrets, clock=SystemClock())
    try:
        factory.read_mode(db)
    except DATABASE_DOWN:
        log.warning("database_unavailable", process="api")  # requests get 503 until it is back
    uvicorn.run(
        app,
        host=settings.api.host,
        port=settings.api.port,
        proxy_headers=True,  # the client address comes from the reverse proxy on this host
        forwarded_allow_ips="127.0.0.1",
        server_header=False,
        log_config=None,  # the standard logging set up by configure_logging, with redaction
    )
    return EXIT_OK


def cmd_telegram(args: argparse.Namespace, secrets: Secrets) -> int:
    settings = read_settings(args)
    db = factory.open_database(secrets)
    bot = factory.build_telegram(
        db=db, settings=settings, secrets=secrets, clock=SystemClock(), config=Path(args.config)
    )
    try:
        factory.read_mode(db)
    except DATABASE_DOWN:
        log.warning("database_unavailable", process="telegram")  # the bot waits for it

    async def run() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, bot.stop)
        await bot.run()

    asyncio.run(run())
    return EXIT_OK


# ====================================================================== operator


def operator_database(secrets: Secrets) -> Database:
    """The database for an operator command, refused unless it is at the latest migration."""
    db = factory.open_database(secrets)
    factory.read_mode(db)
    return db


def cmd_db_upgrade(args: argparse.Namespace, secrets: Secrets) -> int:
    db = factory.open_database(secrets)
    try:
        result = migrate.upgrade(db.engine)
    except migrate.SchemaMismatch as exc:
        raise admin.Refused(
            "il database non corrisponde allo schema atteso e non lo tocco. Differenze: "
            + "; ".join(exc.differences)
        ) from None
    except migrate.UnknownRevision as exc:
        raise admin.Refused(migrate.unknown_revision(str(exc))) from None
    db.ensure_system_state()
    done = {
        "created": f"Database creato (revisione {result.after}).",
        "adopted": (
            f"Database esistente uguale allo schema atteso: segnato come revisione "
            f"{result.after}, senza modifiche ai dati."
        ),
        "migrated": f"Database aggiornato dalla revisione {result.before} alla {result.after}.",
        "current": f"Database già aggiornato (revisione {result.after}).",
    }
    print(f"{done[result.how]} Modalità: {factory.read_mode(db).value}.")
    return EXIT_OK


def cmd_db_copy(args: argparse.Namespace, secrets: Secrets) -> int:
    """Everything from a SQLite file into the configured database, which must be empty."""
    path = Path(args.source)
    if not path.is_file():
        raise admin.Refused(f"file non trovato: {path}")
    target = factory.open_database(secrets)
    url = target.engine.url
    if url.get_backend_name() == "sqlite" and Path(url.database or "").resolve() == path.resolve():
        raise admin.Refused(
            f"{path} è il database configurato: la copia va verso un altro database "
            "(KSB_DATABASE_URL)"
        )
    source = make_engine(f"sqlite:///{path}")
    held = []
    try:
        for where, engine in (("di origine", source), ("di destinazione", target.engine)):
            for name in LOCKED:
                lock = lock_for(engine, name)
                try:
                    taken = lock.acquire()
                except OSError as exc:
                    raise admin.Refused(
                        f"non posso usare i file accanto a {path} ({exc.strerror}): la cartella "
                        f"{path.parent} e i suoi file devono essere dell'utente che lancia il "
                        f"comando (uid {os.getuid()})"
                    ) from None
                if not taken:
                    raise admin.Refused(
                        f"sul database {where} è ancora acceso il processo {name}: fermalo "
                        "prima della copia"
                    )
                held.append(lock)
        copied = transfer.copy_database(source, target.engine)
    except transfer.CopyRefused as exc:
        raise admin.Refused(str(exc)) from None
    finally:
        for lock in reversed(held):
            lock.release()
        source.dispose()
    target.ensure_system_state()
    tables = ", ".join(f"{name} {count}" for name, count in copied.rows.items() if count)
    print(f"Copia riuscita da {path}: {copied.total} righe ({tables or 'nessuna'}).")
    mode = factory.read_mode(target).value
    print(f"Database pronto (revisione {migrate.head()}). Modalità: {mode}.")
    print(f"{path} resta com'è: tienilo finché il bot non gira bene sul database nuovo.")
    return EXIT_OK


def cmd_mode(args: argparse.Namespace, secrets: Secrets) -> int:
    target = Mode(args.target)
    settings = read_settings(args)
    db = operator_database(secrets)
    clock = SystemClock()
    lock = lock_for(db.engine, "engine")
    if not lock.acquire():
        raise admin.Refused("l'engine è in funzione: fermalo prima di cambiare modalità")
    try:
        current = factory.read_mode(db)
        going_live = target is Mode.LIVE and current is not Mode.LIVE
        if going_live and not confirm_live(db, current, settings, secrets, clock):
            print(f"Annullato: la modalità resta {current.value}.")
            return EXIT_OK
        previous = admin.switch_mode(db, target, actor=ACTOR, clock=clock)
    finally:
        lock.release()
    if previous is target:
        print(f"La modalità è già {target.value}.")
    else:
        print(
            f"Modalità cambiata: {previous.value} → {target.value}. "
            "Avvia l'engine; il guardian si adegua da solo."
        )
    if target is Mode.LIVE and previous is not target:
        print_capital(admin.capital_view(db), settings.quote_asset)
        print(
            "Il bot apre posizioni solo con il capitale assegnato: registralo con "
            "'ksb capital deposit IMPORTO'."
        )
    return EXIT_OK


LIVE_FIRST = "live"
LIVE_SECOND = "denaro reale"


def confirm_live(
    db: Database, current: Mode, settings: Settings, secrets: Secrets, clock: Clock
) -> bool:
    """The pre-live checks, then two confirmations typed at a terminal. Engine lock held."""
    if not sys.stdin.isatty():
        raise admin.Refused("il passaggio a live va confermato due volte da un terminale")
    with db.transaction() as s:
        positions, orders = admin.open_items(s, current)
    if positions or orders:
        raise admin.Refused(
            f"in modalità {current.value} ci sono ancora {positions} posizioni e "
            f"{orders} ordini aperti: chiudili prima di cambiare modalità"
        )
    print("Controlli pre-live: chiave API, simboli, saldo...")
    try:
        factory.mode_check(settings, secrets, clock)(Mode.LIVE)
    except ExchangeError as exc:
        raise admin.Refused(f"Binance non ha risposto ai controlli pre-live: {exc}") from None
    free = free_balance(settings, secrets, clock, Mode.LIVE)
    print(
        "Chiave API: solo lettura e trading spot, solo dall'IP di questo server. "
        f"Simboli quotati: {len(settings.symbols)}. "
        f"Saldo libero sul conto: {messages.num(free)} {settings.quote_asset}."
    )
    print(f"ATTENZIONE: in live il bot opera con denaro reale. Modalità attuale: {current.value}.")
    return typed(f"Prima conferma: scrivi '{LIVE_FIRST}': ", LIVE_FIRST) and typed(
        f"Seconda conferma: scrivi '{LIVE_SECOND}': ", LIVE_SECOND
    )


def typed(prompt: str, expected: str) -> bool:
    try:
        return input(prompt).strip().lower() == expected
    except EOFError:
        return False


def cmd_capital(args: argparse.Namespace, secrets: Secrets) -> int:
    settings = read_settings(args)
    asset = settings.quote_asset
    db = operator_database(secrets)
    if args.action == "show":
        print_capital(admin.capital_view(db), asset)
        return EXIT_OK

    amount = parse_number(args.amount, "importo")
    kind = CapitalEventKind.DEPOSIT if args.action == "deposit" else CapitalEventKind.WITHDRAWAL
    clock = SystemClock()
    mode = factory.read_mode(db)
    admin.check_capital_mode(mode)
    free = None
    if kind is CapitalEventKind.DEPOSIT:
        free = free_balance(settings, secrets, clock, mode)
    before = admin.capital_view(db)
    after = before.allocated + (amount if kind is CapitalEventKind.DEPOSIT else -amount)
    verb = "Deposito" if kind is CapitalEventKind.DEPOSIT else "Prelievo"
    print(
        f"{verb} di {messages.num(amount)} {asset} in modalità {mode.value}: il capitale "
        f"assegnato al bot passa da {messages.num(before.allocated)} "
        f"a {messages.num(after)} {asset}."
    )
    if free is not None:
        print(f"Saldo libero di {asset} sul conto: {messages.num(free)}.")
    if not args.yes and not confirm():
        print("Annullato: nulla è stato registrato.")
        return EXIT_OK
    view = admin.record_capital(
        db,
        mode=mode,
        kind=kind,
        amount=amount,
        asset=asset,
        free_balance=free,
        actor=ACTOR,
        clock=clock,
        note=args.note,
    )
    print("Registrato.")
    print_capital(view, asset)
    return EXIT_OK


def free_balance(settings: Settings, secrets: Secrets, clock: Clock, mode: Mode) -> Decimal:
    """The free quote balance of the Binance account of ``mode`` (testnet or live)."""
    balances = factory.account_exchange(mode, settings, secrets, clock).fetch_balances()
    entry = balances.get(settings.quote_asset)
    return Decimal(0) if entry is None else entry.free


def confirm() -> bool:
    if not sys.stdin.isatty():
        raise admin.Refused("serve una conferma: aggiungi --yes per procedere senza terminale")
    try:
        return input("Confermi? Scrivi 'si' per procedere: ").strip().lower() in ("si", "sì")
    except EOFError:
        return False


def cmd_signal_inject(args: argparse.Namespace, secrets: Secrets) -> int:
    db = operator_database(secrets)
    clock = SystemClock()
    stored = admin.inject_signal(
        db,
        strategy=args.strategy,
        symbol=args.symbol,
        action=Action(args.action),
        timeframe=Timeframe(args.timeframe),
        clock=clock,
        order_type=EntryOrderType(args.order_type),
        price=optional_number(args.price, "--price"),
        stop_loss=optional_number(args.stop, "--stop"),
        take_profit=optional_number(args.take_profit, "--take-profit"),
        trailing_stop_pct=optional_number(args.trailing, "--trailing"),
    )
    if stored.duplicate:
        print(f"Segnale già presente (id {stored.record_id}): non salvato di nuovo.")
        return EXIT_OK
    print(f"Segnale salvato (id {stored.record_id}).")
    if args.no_wait:
        return EXIT_OK
    status, reason = wait_for_verdict(db, stored.record_id)
    if status is SignalStatus.RECEIVED:
        print(
            f"Nessun esito dopo {int(VERDICT_WAIT_SECONDS)} secondi: l'engine è in funzione? "
            "Il segnale resta in coda finché non scade."
        )
    elif status is SignalStatus.APPROVED:
        print("Approvato, esecuzione ancora in corso: controlla con 'ksb status'.")
    else:
        print(f"Esito: {VERDICTS[status]}" + (f" ({reason})" if reason else "") + ".")
    return EXIT_OK


def wait_for_verdict(
    db: Database,
    record_id: int,
    *,
    timeout: float = VERDICT_WAIT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[SignalStatus, str | None]:
    """The final status of a signal, or the current one after ``timeout`` seconds."""
    waited = 0.0
    while True:
        status, reason = admin.signal_outcome(db, record_id)
        if status in VERDICTS or waited >= timeout:
            return status, reason
        sleep(1.0)
        waited += 1.0


def cmd_status(args: argparse.Namespace, secrets: Secrets) -> int:
    settings = read_settings(args)
    asset = settings.quote_asset
    clock = SystemClock()
    info = admin.status(operator_database(secrets), clock)
    now = clock.now()
    print(f"Modalità: {info.mode.value}")
    if info.entries_allowed:
        print("Nuovi ingressi: consentiti")
    else:
        print("Nuovi ingressi: BLOCCATI · " + (", ".join(info.blocks) or "kill switch"))
    for beat in info.processes:
        ago = int((now - beat.last_beat_at).total_seconds())
        print(f"{beat.component}: {beat.status}, ultimo segnale di vita {ago} s fa")
    if not info.processes:
        print("Processi: nessuno ha mai segnalato la propria attività")
    if info.equity is not None and info.equity_at is not None:
        drawdown = messages.num(info.drawdown_pct or Decimal(0), 2)
        print(
            f"Equity: {messages.num(info.equity, 2)} {asset} "
            f"(alle {messages.local_time(info.equity_at)}), drawdown {drawdown}%"
        )
    print_capital(info.capital, asset, recent=False)
    print(f"Posizioni aperte: {len(info.positions)} · ordini non conclusi: {info.open_orders}")
    for p in info.positions:
        entry = "-" if p.avg_entry_price is None else messages.price(p.avg_entry_price)
        stop = "nessuno" if p.stop_loss is None else messages.price(p.stop_loss)
        target = "" if p.take_profit is None else f", target {messages.price(p.take_profit)}"
        print(
            f"  {p.symbol} ({p.strategy}) {p.status}: {messages.num(p.quantity)} "
            f"a {entry}, stop {stop}{target}"
        )
    return EXIT_OK


def print_capital(view: admin.CapitalView, asset: str, *, recent: bool = True) -> None:
    print(
        f"Capitale ({view.mode.value}): assegnato {messages.num(view.allocated, 2)} {asset}, "
        f"PnL realizzato {messages.money(view.realized, asset)}, "
        f"non investito {messages.num(view.cash, 2)} {asset}"
    )
    if not recent:
        return
    for row in view.recent:
        note = f" · {row.note}" if row.note else ""
        print(
            f"  {messages.local_time(row.ts)} {row.kind.value} "
            f"{messages.money(row.amount, asset)} ({row.actor}){note}"
        )


# ====================================================================== plumbing


def cmd_data_download(args: argparse.Namespace) -> int:
    from ksb.research import commands  # pandas: loaded only by the research commands

    return commands.download(read_settings(args), args)


def cmd_walkforward(args: argparse.Namespace) -> int:
    from ksb.research import commands

    try:
        return commands.walkforward(read_settings(args), args)
    except ValueError as exc:
        raise StartupRefused(str(exc)) from None


def cmd_backtest(args: argparse.Namespace) -> int:
    from ksb.research import commands

    try:
        return commands.backtest(read_settings(args), args)
    except ValueError as exc:
        raise StartupRefused(str(exc)) from None


def read_settings(args: argparse.Namespace) -> Settings:
    try:
        return load_settings(args.config)
    except FileNotFoundError:
        raise StartupRefused(f"file di configurazione non trovato: {args.config}") from None
    except ValueError as exc:  # includes pydantic's ValidationError
        raise StartupRefused(f"configurazione non valida ({args.config}): {exc}") from None


def parse_number(text: str, name: str) -> Decimal:
    if not NUMBER.match(text):
        raise admin.Refused(f"{name}: numero non valido '{text}' (usa il punto per i decimali)")
    return Decimal(text)


def optional_number(text: str | None, name: str) -> Decimal | None:
    return None if text is None else parse_number(text, name)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ksb", description="Kalarz Signals BOT")
    parser.add_argument(
        "--config",
        default=os.environ.get("KSB_CONFIG") or DEFAULT_CONFIG,
        help="file YAML delle impostazioni (predefinito: $KSB_CONFIG o config/settings.yaml)",
    )
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMANDO")

    vault = commands.add_parser("secrets", help="file cifrato dei segreti").add_subparsers(
        dest="secrets_command", required=True, metavar="AZIONE"
    )
    change = vault.add_parser("set", help="crea o modifica i segreti (valori nascosti)")
    change.add_argument("names", nargs="*", metavar="NOME", help="solo questi (predefinito: tutti)")
    change.set_defaults(handler=secret_commands.cmd_secrets_set, standalone=True)
    load = vault.add_parser("import", help="importa i segreti di un file .env")
    load.add_argument("file", help="es. .env")
    load.set_defaults(handler=secret_commands.cmd_secrets_import, standalone=True)
    commands.add_parser(
        "unlock", help="decifra i segreti in RAM per i processi (dopo ogni riavvio)"
    ).set_defaults(handler=secret_commands.cmd_unlock, standalone=True)

    db = commands.add_parser("db", help="database").add_subparsers(
        dest="db_command", required=True, metavar="AZIONE"
    )
    for name, text in (
        ("upgrade", "crea o aggiorna lo schema del database (migrazioni)"),
        ("init", "come upgrade (nome di prima)"),
    ):
        db.add_parser(name, help=text).set_defaults(handler=cmd_db_upgrade)
    copy = db.add_parser(
        "copy", help="copia tutti i dati da un file SQLite nel database configurato, vuoto"
    )
    copy.add_argument("source", metavar="FILE", help="il file SQLite, es. data/ksb.db")
    copy.set_defaults(handler=cmd_db_copy)

    for name, text, run in (
        ("engine", "avvia l'engine", cmd_engine),
        ("guardian", "avvia il guardian", cmd_guardian),
        ("api", "avvia l'API dei webhook", cmd_api),
        ("telegram", "avvia il bot Telegram", cmd_telegram),
    ):
        commands.add_parser(name, help=text).set_defaults(handler=run, process=name)

    mode = commands.add_parser("mode", help="cambia modalità (engine fermo, nulla di aperto)")
    mode.add_argument("target", choices=[m.value for m in Mode])
    mode.set_defaults(handler=cmd_mode)

    capital = commands.add_parser("capital", help="capitale assegnato al bot").add_subparsers(
        dest="action", required=True, metavar="AZIONE"
    )
    capital.add_parser("show", help="capitale e movimenti").set_defaults(handler=cmd_capital)
    for name, text in (("deposit", "assegna capitale"), ("withdraw", "toglie capitale")):
        move = capital.add_parser(name, help=f"{text} al bot (testnet)")
        move.add_argument("amount", help="importo nella valuta di quotazione, es. 1000 o 250.50")
        move.add_argument("--note", help="nota per l'audit")
        move.add_argument("--yes", action="store_true", help="non chiedere conferma")
        move.set_defaults(handler=cmd_capital)

    sig = commands.add_parser("signal", help="segnali").add_subparsers(
        dest="signal_command", required=True, metavar="AZIONE"
    )
    inject = sig.add_parser(
        "inject", help="segnale manuale: passa da Validator e Risk Manager come ogni altro"
    )
    inject.add_argument("action", choices=[Action.BUY.value, Action.CLOSE.value])
    inject.add_argument("symbol", help="es. BTC/USDC")
    inject.add_argument("--strategy", required=True, help="strategia attiva in settings")
    inject.add_argument("--timeframe", default="1h", choices=[t.value for t in Timeframe])
    inject.add_argument("--order-type", default="market", choices=[t.value for t in EntryOrderType])
    inject.add_argument("--price", help="prezzo di riferimento (obbligatorio per buy)")
    inject.add_argument("--stop", help="stop loss (obbligatorio per buy)")
    inject.add_argument("--take-profit")
    inject.add_argument("--trailing", help="trailing stop in percentuale")
    inject.add_argument("--no-wait", action="store_true", help="non aspettare l'esito")
    inject.set_defaults(handler=cmd_signal_inject)

    commands.add_parser("status", help="stato del sistema").set_defaults(handler=cmd_status)

    data = commands.add_parser("data", help="dati storici").add_subparsers(
        dest="data_command", required=True, metavar="AZIONE"
    )
    download = data.add_parser(
        "download", help="scarica o aggiorna le candele (dati pubblici di Binance, senza chiavi)"
    )
    download.add_argument("--symbol", action="append", help="es. BTC/USDC (ripetibile)")
    download.add_argument(
        "--timeframe", action="append", choices=[t.value for t in Timeframe], help="ripetibile"
    )
    download.add_argument(
        "--traded",
        action="store_true",
        help="le coppie del paniere invece di quelle di research.history_quote",
    )
    download.set_defaults(handler=cmd_data_download, offline=True)

    walk = commands.add_parser(
        "walkforward", help="analisi walk-forward delle strategie, con report e grafici"
    )
    walk.add_argument("--strategy", action="append", help="solo questa strategia (ripetibile)")
    walk.add_argument("--out", help="cartella del report (predefinita: in research.reports_dir)")
    walk.set_defaults(handler=cmd_walkforward, offline=True)

    test = commands.add_parser(
        "backtest", help="backtest di una strategia con i parametri attuali (non out-of-sample)"
    )
    test.add_argument("strategy", help="nome della strategia nel file di configurazione")
    test.add_argument("symbol", help="es. BTC/USDC, BTC, oppure tutti")
    test.add_argument("timeframe", help="1h, 4h, 1d...")
    test.add_argument("period", help="es. 30d, 12w, 6m, 2y")
    test.add_argument("--update", action="store_true", help="aggiorna prima le candele")
    test.add_argument("--chart", help="file PNG del grafico dell'equity")
    test.set_defaults(handler=cmd_backtest, offline=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging(level=args.log_level, secrets=[])
    if getattr(args, "offline", False) or getattr(args, "standalone", False):
        # Research: no database, no keys. Secrets and unlock: only the passphrase.
        alone: Callable[[argparse.Namespace], int] = args.handler
        return run_command(args, lambda: alone(args))
    process = getattr(args, "process", "cli")
    try:
        secrets = load_secrets(process, wait=unlock_waiter(process) if process in WAITING else None)
    except SecretsError as exc:
        print(f"Errore nei segreti: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    if secrets is None:
        return EXIT_OK
    configure_logging(level=args.log_level, secrets=secrets.secret_values())
    handler: Callable[[argparse.Namespace, Secrets], int] = args.handler
    return run_command(args, lambda: handler(args, secrets))


def unlock_waiter(process: str) -> Callable[[], bool]:
    """Wait a little for ``ksb unlock``, saying so now and then. SIGTERM stops the process."""
    said: list[float] = []

    def wait() -> bool:
        now = time.monotonic()
        if not said or now - said[0] >= UNLOCK_LOG_SECONDS:
            log.warning("waiting_for_unlock", process=process, hint="ksb unlock")
            said[:] = [now]
        time.sleep(UNLOCK_POLL_SECONDS)
        return True

    return wait


def run_command(args: argparse.Namespace, command: Callable[[], int]) -> int:
    try:
        return command()
    except (StartupRefused, admin.Refused, SecretsError) as exc:
        log.error("refused", command=args.command, reason=str(exc))
        print(f"Rifiutato: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except ExchangeError as exc:  # the adapter's messages hold no URL, key or signature
        log.error("exchange_error", command=args.command, error=str(exc))
        print(f"Errore dell'exchange: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except Exception:
        # Logged through the redaction filter: a traceback printed by Python would not be.
        log.exception("command_failed", command=args.command)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
