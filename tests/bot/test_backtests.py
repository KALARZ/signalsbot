"""/backtest's child process: what it gets, what comes back, and that it is stopped."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from ksb.telegram_bot.backtests import Backtests, Outcome, well_formed

EXAMPLE_SETTINGS = Path(__file__).resolve().parents[2] / "config" / "settings.example.yaml"

#: Stands in for ``ksb.cli``: the strategy argument says how it behaves.
FAKE_CLI = """
import json, os, pathlib, sys, time
argv = sys.argv[1:]
strategy = argv[argv.index("backtest") + 1]
if strategy == "slow":
    pathlib.Path(os.environ["FAKE_PID_FILE"]).write_text(str(os.getpid()))
    time.sleep(60)
if strategy == "refused":
    print("Rifiutato: periodo troppo corto (almeno 7 giorni)", file=sys.stderr)
    sys.exit(2)
if strategy == "exchange":
    print("Errore dell'exchange: Binance non risponde", file=sys.stderr)
    sys.exit(1)
if strategy == "crash":
    raise RuntimeError("a bug")
pathlib.Path(argv[argv.index("--chart") + 1]).write_bytes(b"PNG")
secrets = sorted(k for k in os.environ if k.startswith("KSB_"))
print(json.dumps({"argv": argv, "ksb": secrets}))
"""


def _backtests(timeout: float = 30) -> Backtests:
    return Backtests(
        config="/srv/ksb/settings.yaml", timeout=timeout, program=(sys.executable, "-c", FAKE_CLI)
    )


def _run(backtests: Backtests, strategy: str) -> Outcome:
    return asyncio.run(backtests.run(strategy, "BTC", "4h", "6m"))


def _gone(pid: int) -> bool:
    """Ended: no process, or a zombie waiting to be reaped."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return True
    return state in ("Z", "X")


def test_the_report_and_the_chart_come_from_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KSB_TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("KSB_DATABASE_URL", "postgresql://ksb:secret@db/ksb")

    outcome = _run(_backtests(), "ok")

    assert outcome.ok and outcome.chart == b"PNG"
    seen = json.loads(outcome.text)
    chart = seen["argv"][-1]
    assert seen["argv"] == [
        "--config",
        "/srv/ksb/settings.yaml",
        "--log-level",
        "ERROR",
        "backtest",
        "ok",
        "BTC",
        "4h",
        "6m",
        "--update",
        "--chart",
        chart,
    ]
    assert seen["ksb"] == []  # no secret reaches the child
    assert not Path(chart).exists()  # the temporary folder is gone


def test_a_refusal_and_an_exchange_error_are_told() -> None:
    refused = _run(_backtests(), "refused")
    assert (refused.ok, refused.refused) == (False, "periodo troppo corto (almeno 7 giorni)")
    exchange = _run(_backtests(), "exchange")
    assert exchange.refused == "Errore dell'exchange: Binance non risponde"


def test_a_crash_is_logged_not_shown() -> None:
    with capture_logs() as logs:
        outcome = _run(_backtests(), "crash")

    assert (outcome.ok, outcome.refused, outcome.timed_out) == (False, None, False)
    [failed] = [e for e in logs if e["event"] == "backtest_failed"]
    assert failed["code"] == 1 and "RuntimeError: a bug" in failed["errors"]


def test_a_backtest_out_of_time_is_killed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    monkeypatch.setenv("FAKE_PID_FILE", str(pid_file))
    started = time.monotonic()

    outcome = _run(_backtests(timeout=2), "slow")

    assert outcome.timed_out and not outcome.ok
    assert time.monotonic() - started < 15
    assert _gone(int(pid_file.read_text()))


def test_the_child_is_killed_when_the_bot_stops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "pid"
    monkeypatch.setenv("FAKE_PID_FILE", str(pid_file))

    async def main() -> int:
        task = asyncio.create_task(_backtests().run("slow", "BTC", "4h", "6m"))
        for _ in range(500):
            if pid_file.exists() and pid_file.read_text():
                break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return int(pid_file.read_text())

    pid = asyncio.run(main())

    deadline = time.monotonic() + 10
    while not _gone(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(pid)


def test_the_real_command_refuses_with_its_reason() -> None:
    """``ksb backtest`` itself: a wrong strategy is refused before any download."""
    backtests = Backtests(config=str(EXAMPLE_SETTINGS), timeout=120)

    outcome = asyncio.run(backtests.run("nope", "BTC", "4h", "6m"))

    assert outcome.refused is not None
    assert outcome.refused.startswith("strategia sconosciuta 'nope' (disponibili: ")
    assert "rotation" in outcome.refused


def test_the_arguments_have_a_plain_shape() -> None:
    assert well_formed(["rotation", "tutti", "1d", "2y"])
    assert well_formed(["trend", "BTC/USDC", "4h", "30d"])
    for wrong in (
        [],
        ["trend", "BTC", "4h"],
        ["trend", "BTC", "4h", "6m", "--update"],
        ["Trend", "BTC", "4h", "6m"],
        ["trend", "BTC;ls", "4h", "6m"],
        ["trend", "BTC", "4h", "-6m"],
        ["trend", "BTC", "--chart", "6m"],
    ):
        assert not well_formed(wrong), wrong
