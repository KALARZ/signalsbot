"""Command line: exit codes, confirmations, restarts on a mode change, waiting for the database."""

from __future__ import annotations

import io
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from ksb import cli
from ksb.config.settings import load_settings
from ksb.core.enums import CapitalEventKind, Mode, PositionSide, PositionStatus, SignalStatus
from ksb.db.models import CapitalEvent, Position, SignalRecord
from ksb.db.session import Database, system_state
from ksb.execution.adapters.base import Balance, ExchangeUnavailable
from ksb.runtime import admin, factory
from ksb.runtime.errors import LockLost, ModeChanged
from ksb.runtime.locks import lock_for
from ksb.strategies import configured_strategies

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config" / "settings.example.yaml"


@pytest.fixture
def db_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    url = f"sqlite:///{tmp_path / 'ksb.db'}"
    monkeypatch.setenv("KSB_DATABASE_URL", url)
    monkeypatch.setenv("KSB_CONFIG", str(EXAMPLE))
    monkeypatch.setattr(cli, "configure_logging", lambda **_: None)  # no global logging changes
    yield url


@pytest.fixture
def db(db_url: str) -> Database:
    assert cli.main(["db", "init"]) == 0
    return Database.from_url(db_url)


def _set_mode(db: Database, mode: Mode) -> None:
    with db.transaction() as s:
        system_state(s).mode = mode


class FakeAccount:
    def __init__(self, free: str) -> None:
        self.free = D(free)

    def fetch_balances(self) -> dict[str, Balance]:
        return {"USDC": Balance("USDC", self.free, D(0))}


class Phone:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return True


# ---------------------------------------------------------------------- files


def test_the_example_settings_are_valid() -> None:
    settings = load_settings(EXAMPLE)

    assert not settings.api.enabled and settings.strategy("manual") is not None
    built = configured_strategies(settings)  # every strategy of the example builds
    assert [name for name in built if settings.strategies[name].enabled] == ["rotation"]
    secret_key = re.compile(r"^\s*[a-z_]*(secret|token|password|api_key)[a-z_]*\s*:", re.M)
    assert not secret_key.search(EXAMPLE.read_text(encoding="utf-8"))


def test_the_env_example_holds_names_only() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assignments = [line for line in lines if line and not line.startswith("#")]

    assert assignments and all(re.fullmatch(r"KSB_[A-Z_]+=", line) for line in assignments)


# ---------------------------------------------------------------------- operator commands


def test_without_a_database_url_nothing_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("KSB_DATABASE_URL", raising=False)
    monkeypatch.setattr(cli, "configure_logging", lambda **_: None)

    assert cli.main(["status"]) == cli.EXIT_REFUSED
    assert "KSB_DATABASE_URL" in capsys.readouterr().err


def test_db_upgrade_then_status(db_url: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["db", "upgrade"]) == 0
    assert cli.main(["db", "init"]) == 0  # the old name still works; again: nothing changes
    assert cli.main(["status"]) == 0

    out = capsys.readouterr().out
    assert "Database creato (revisione 0001). Modalità: paper." in out
    assert "Database già aggiornato (revisione 0001). Modalità: paper." in out
    assert "Modalità: paper" in out and "Nuovi ingressi: consentiti" in out


def test_a_missing_settings_file_is_refused(
    db: Database, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--config", str(tmp_path / "nope.yaml"), "status"]) == cli.EXIT_REFUSED
    assert "non trovato" in capsys.readouterr().err


def test_the_mode_changes_only_with_the_engine_stopped(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    engine_lock = lock_for(db.engine, "engine")
    assert engine_lock.acquire()
    try:
        assert cli.main(["mode", "testnet"]) == cli.EXIT_REFUSED
        assert "fermalo" in capsys.readouterr().err
    finally:
        engine_lock.release()

    assert cli.main(["mode", "testnet"]) == 0
    assert "paper → testnet" in capsys.readouterr().out
    assert cli.main(["mode", "live"]) == cli.EXIT_REFUSED  # no terminal to confirm it
    assert "da un terminale" in capsys.readouterr().err
    with db.transaction() as s:
        assert system_state(s).mode is Mode.TESTNET
    assert lock_for(db.engine, "engine").acquire()  # the command released the lock


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _live_checks(monkeypatch: pytest.MonkeyPatch, refusal: str | None = None) -> list[Mode]:
    checked: list[Mode] = []

    def mode_check(*_args: Any) -> Any:
        def check(mode: Mode) -> None:
            checked.append(mode)
            if refusal is not None:
                raise factory.StartupRefused(refusal)

        return check

    monkeypatch.setattr(factory, "mode_check", mode_check)
    monkeypatch.setattr(factory, "live_exchange", lambda *_: FakeAccount("2500"))
    monkeypatch.setattr("sys.stdin", Terminal())
    return checked


def test_live_is_checked_then_confirmed_twice_at_the_terminal(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_mode(db, Mode.TESTNET)
    checked = _live_checks(monkeypatch)
    answers = iter(["live", "no", "LIVE", " Denaro Reale "])
    prompts: list[str] = []

    def typed(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", typed)

    assert cli.main(["mode", "live"]) == 0  # the second confirmation was not given
    out = capsys.readouterr().out
    assert "Saldo libero sul conto: 2.500 USDC" in out and "denaro reale" in out
    assert "Annullato: la modalità resta testnet." in out
    with db.transaction() as s:
        assert system_state(s).mode is Mode.TESTNET

    assert cli.main(["mode", "live"]) == 0
    out = capsys.readouterr().out
    assert "Modalità cambiata: testnet → live." in out
    assert "Capitale (live): assegnato 0,00 USDC" in out
    assert "ksb capital deposit" in out
    assert checked == [Mode.LIVE, Mode.LIVE]
    assert (
        prompts
        == [
            "Prima conferma: scrivi 'live': ",
            "Seconda conferma: scrivi 'denaro reale': ",
        ]
        * 2
    )
    with db.transaction() as s:
        assert system_state(s).mode is Mode.LIVE
    assert lock_for(db.engine, "engine").acquire()


def test_live_is_refused_before_any_question_when_a_check_fails(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checked = _live_checks(monkeypatch, refusal="chiave API di Binance non sicura: prelievi")
    monkeypatch.setattr("builtins.input", lambda _prompt: pytest.fail("asked"))

    assert cli.main(["mode", "live"]) == cli.EXIT_REFUSED
    assert "prelievi" in capsys.readouterr().err
    assert checked == [Mode.LIVE]

    with db.transaction() as s:
        s.add(
            Position(
                mode=Mode.PAPER,
                venue="paper",
                strategy="trend",
                symbol="BTC/USDC",
                side=PositionSide.LONG,
                status=PositionStatus.OPEN,
                quantity=D("0.01"),
            )
        )
    assert cli.main(["mode", "live"]) == cli.EXIT_REFUSED
    assert "1 posizioni" in capsys.readouterr().err
    assert checked == [Mode.LIVE]  # nothing open is the first condition
    with db.transaction() as s:
        assert system_state(s).mode is Mode.PAPER


def test_a_live_deposit_reads_the_real_account(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_mode(db, Mode.LIVE)
    monkeypatch.setattr(factory, "live_exchange", lambda *_: FakeAccount("800"))
    monkeypatch.setattr(factory, "testnet_exchange", lambda *_: pytest.fail("testnet"))

    assert cli.main(["capital", "deposit", "500", "--yes"]) == 0

    out = capsys.readouterr().out
    assert "in modalità live" in out and "Saldo libero di USDC sul conto: 800" in out
    with db.transaction() as s:
        assert s.scalars(select(CapitalEvent.mode)).all() == [Mode.LIVE]


def test_a_deposit_reads_the_free_balance_and_records_the_capital(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_mode(db, Mode.TESTNET)
    monkeypatch.setattr(factory, "testnet_exchange", lambda *_: FakeAccount("1500"))

    assert cli.main(["capital", "deposit", "1000", "--yes", "--note", "prova"]) == 0
    assert cli.main(["capital", "deposit", "600", "--yes"]) == cli.EXIT_REFUSED

    out = capsys.readouterr().out
    assert "passa da 0 a 1.000 USDC" in out and "Saldo libero di USDC sul conto: 1.500" in out
    with db.transaction() as s:
        assert s.scalars(select(CapitalEvent.amount)).all() == [D("1000")]


@pytest.mark.parametrize("amount", ["1e5", "-100", "1,000", "100.5.5", "abc"])
def test_amounts_are_plain_positive_numbers(db: Database, amount: str) -> None:
    _set_mode(db, Mode.TESTNET)

    assert cli.main(["capital", "withdraw", amount, "--yes"]) == cli.EXIT_REFUSED


def test_capital_moves_are_confirmed_on_the_terminal(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_mode(db, Mode.TESTNET)
    monkeypatch.setattr(factory, "testnet_exchange", lambda *_: FakeAccount("1500"))

    monkeypatch.setattr("sys.stdin", io.StringIO())  # no terminal: --yes is needed
    assert cli.main(["capital", "deposit", "100"]) == cli.EXIT_REFUSED

    monkeypatch.setattr("sys.stdin", Terminal())
    answers = iter(["no", "si"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert cli.main(["capital", "deposit", "100"]) == 0
    assert "Annullato" in capsys.readouterr().out
    assert cli.main(["capital", "deposit", "100"]) == 0
    with db.transaction() as s:
        assert s.scalars(select(CapitalEvent.kind)).all() == [CapitalEventKind.DEPOSIT]


def test_an_exchange_error_is_reported_without_a_traceback(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_mode(db, Mode.TESTNET)

    class Unreachable:
        def fetch_balances(self) -> dict[str, Balance]:
            raise ExchangeUnavailable("Binance HTTP 451 0: Service unavailable")

    monkeypatch.setattr(factory, "testnet_exchange", lambda *_: Unreachable())

    assert cli.main(["capital", "deposit", "100", "--yes"]) == cli.EXIT_ERROR
    assert "Errore dell'exchange: Binance HTTP 451" in capsys.readouterr().err


def test_capital_is_not_moved_by_hand_in_paper(db: Database) -> None:
    assert cli.main(["capital", "deposit", "100", "--yes"]) == cli.EXIT_REFUSED
    assert cli.main(["capital", "show"]) == 0


def test_a_manual_signal_is_stored_for_the_engine(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["signal", "inject", "buy", "BTC/USDC", "--strategy", "manual", "--no-wait"]

    assert cli.main([*args, "--price", "90000", "--stop", "88200"]) == 0
    assert cli.main([*args, "--price", "90000"]) == cli.EXIT_REFUSED  # no stop

    assert "Segnale salvato" in capsys.readouterr().out
    with db.transaction() as s:
        record = s.scalars(select(SignalRecord)).one()
        assert (record.symbol, record.stop_loss, record.meta) == (
            "BTC/USDC",
            D("88200"),
            {"origin": "cli"},
        )


def test_the_verdict_is_awaited_for_a_while(db: Database) -> None:
    stored = admin.inject_signal(
        db,
        strategy="manual",
        symbol="BTC/USDC",
        action=cli.Action.CLOSE,
        timeframe=cli.Timeframe.H1,
        clock=cli.SystemClock(),
    )
    naps: list[float] = []

    assert cli.wait_for_verdict(db, stored.record_id, timeout=3, sleep=naps.append) == (
        SignalStatus.RECEIVED,
        None,
    )
    assert naps == [1.0, 1.0, 1.0]

    def approve(_seconds: float) -> None:  # risk approved, execution in progress: not final
        with db.transaction() as s:
            s.get_one(SignalRecord, stored.record_id).status = SignalStatus.APPROVED

    assert cli.wait_for_verdict(db, stored.record_id, timeout=2, sleep=approve) == (
        SignalStatus.APPROVED,
        None,
    )

    def reject(_seconds: float) -> None:
        with db.transaction() as s:
            record = s.get_one(SignalRecord, stored.record_id)
            record.status, record.status_reason = SignalStatus.REJECTED, "nessuna posizione"

    assert cli.wait_for_verdict(db, stored.record_id, timeout=30, sleep=reject) == (
        SignalStatus.REJECTED,
        "nessuna posizione",
    )


def test_an_engine_that_must_not_start_exits_with_the_refusal_code(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_mode(db, Mode.LIVE)  # the real account's keys are never read from the environment

    assert cli.main(["engine"]) == cli.EXIT_REFUSED
    assert "KSB_BINANCE_API_KEY" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL  # handlers given back


def test_the_telegram_bot_needs_its_token_and_its_users(
    db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("KSB_TELEGRAM_BOT_TOKEN", raising=False)
    assert cli.main(["telegram"]) == cli.EXIT_REFUSED
    assert "KSB_TELEGRAM_BOT_TOKEN" in capsys.readouterr().err

    monkeypatch.setenv("KSB_TELEGRAM_BOT_TOKEN", "123456:telegram-token")
    assert cli.main(["telegram"]) == cli.EXIT_REFUSED  # the example lists no user
    err = capsys.readouterr().err
    assert "allowed_user_ids" in err
    assert "123456:telegram-token" not in err


def test_the_telegram_bot_runs_until_asked_to_stop(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    class FakeBot:
        def stop(self) -> None:
            ran.append("stop")

        async def run(self) -> None:
            ran.append("run")

    monkeypatch.setattr(factory, "build_telegram", lambda **_: FakeBot())

    assert cli.main(["telegram"]) == cli.EXIT_OK
    assert ran == ["run"]


def test_an_unexpected_error_exits_with_code_one(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(admin, "status", broken)

    assert cli.main(["status"]) == cli.EXIT_ERROR


def test_logging_is_set_up_with_every_secret_to_hide(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "configure_logging", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setenv("KSB_TELEGRAM_BOT_TOKEN", "123456:telegram-token")
    monkeypatch.setenv("KSB_BINANCE_TESTNET_API_SECRET", "testnet-secret-value")

    cli.main(["db", "init"])

    # First without secrets (to log while waiting for them), then with every one of them.
    assert calls[0]["secrets"] == []
    assert {"123456:telegram-token", "testnet-secret-value"} <= set(calls[-1]["secrets"])


# ---------------------------------------------------------------------- processes


class FakeService:
    def __init__(self, action: Callable[[FakeService], None]) -> None:
        self.action = action
        self.stopped = False

    def run(self) -> None:
        self.action(self)

    def stop(self) -> None:
        self.stopped = True


def _modes(monkeypatch: pytest.MonkeyPatch, *results: Mode | Exception) -> None:
    queue = list(results)

    def read_mode(_db: Database) -> Mode:
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(factory, "read_mode", read_mode)


def test_a_process_starts_again_after_a_mode_change_or_a_lost_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "LOCK_LOST_PAUSE_SECONDS", 0)
    _modes(monkeypatch, Mode.PAPER, Mode.TESTNET, Mode.TESTNET)

    def mode_changed(_service: FakeService) -> None:
        raise ModeChanged("da paper a testnet")

    def lock_lost(_service: FakeService) -> None:
        raise LockLost("lock perso")

    def terminated(_service: FakeService) -> None:
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # type: ignore[operator]

    services = [FakeService(mode_changed), FakeService(lock_lost), FakeService(terminated)]
    built: list[Mode] = []

    def build(mode: Mode) -> FakeService:
        built.append(mode)
        return services[len(built) - 1]

    stopping = threading.Event()
    result = cli.serve(object(), build, process="engine", stopping=stopping)  # type: ignore[arg-type]

    assert result == 0 and stopping.is_set()
    assert built == [Mode.PAPER, Mode.TESTNET, Mode.TESTNET]
    assert services[2].stopped  # the signal reached the running service
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_a_refusal_ends_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    _modes(monkeypatch, Mode.LIVE)

    def build(_mode: Mode) -> FakeService:
        raise factory.StartupRefused("no")

    with pytest.raises(factory.StartupRefused):
        cli.serve(object(), build, process="engine", stopping=threading.Event())  # type: ignore[arg-type]


def test_the_database_is_awaited_and_its_absence_alarmed_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "DB_RETRY_SECONDS", 0)
    down = OperationalError("SELECT 1", {}, Exception("connection refused"))
    _modes(monkeypatch, down, down, down, Mode.TESTNET)
    ticks = iter([0.0, 60.0, 130.0, 200.0])
    phone = Phone()

    mode = cli.wait_for_mode(
        object(),  # type: ignore[arg-type]
        threading.Event(),
        process="guardian",
        alerts=phone,
        alert_after=120,
        monotonic=lambda: next(ticks),
    )

    assert mode is Mode.TESTNET
    assert len(phone.sent) == 1 and "guardian" in phone.sent[0] and "130" in phone.sent[0]


def test_waiting_for_the_database_ends_on_request(monkeypatch: pytest.MonkeyPatch) -> None:
    stopping = threading.Event()
    stopping.set()
    _modes(monkeypatch)  # never asked

    assert cli.wait_for_mode(object(), stopping, process="engine") is None  # type: ignore[arg-type]


def test_only_the_engine_loads_the_libraries_of_the_strategies() -> None:
    # The guardian (kill switch), the bot and the API must start even if pandas, numpy
    # or matplotlib were broken, and without their memory.
    code = (
        "import sys\n"
        "from ksb import cli\n"
        "from ksb.runtime import factory\n"
        "import ksb.telegram_bot.backtests\n"
        "heavy = {'pandas', 'numpy', 'matplotlib', 'pyarrow'} & set(sys.modules)\n"
        "if heavy:\n"
        "    sys.exit('loaded: ' + ', '.join(sorted(heavy)))\n"
    )

    done = subprocess.run(  # noqa: S603 - this interpreter and a fixed snippet
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )

    assert done.returncode == 0, done.stderr
