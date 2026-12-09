"""/backtest from Telegram: ``ksb backtest`` in a child process.

A backtest reads months of hourly bars and simulates them in Python: up to a few
minutes of full CPU and a few hundred MB. Inside the bot it would hold the
interpreter, and /pause would wait for it. In a child process the bot keeps
answering, the memory goes back when it ends, it runs below the engine's priority
(``NICE``) and it is stopped after ``TIMEOUT_SECONDS``. The bot runs one at a time.

The child gets the settings file and no secret: it reads public market data only
(``--update`` brings the cached bars up to date) and touches no database.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from ksb.observability.logging import get_logger

TIMEOUT_SECONDS = 600.0
NICE = 10
EXIT_OK, EXIT_REFUSED = 0, 2  # as documented in ksb.cli
REFUSED = "Rifiutato: "
EXCHANGE = "Errore dell'exchange: "
REASON_CHARS = 500
#: The shape of the four arguments (strategy, symbol, timeframe, period); the command
#: itself checks their values and says what is wrong.
SHAPES = (
    re.compile(r"^[a-z][a-z0-9_]{1,40}$"),
    re.compile(r"^[A-Za-z0-9]{1,20}(/[A-Za-z0-9]{1,10})?$"),
    re.compile(r"^[0-9]{1,3}[a-zA-Z]{1,2}$"),
    re.compile(r"^[0-9]{1,4}[a-zA-Z]{1,2}$"),
)

log = get_logger("telegram")


def well_formed(args: Sequence[str]) -> bool:
    return len(args) == len(SHAPES) and all(
        shape.match(arg) for shape, arg in zip(SHAPES, args, strict=True)
    )


def child_environment() -> dict[str, str]:
    """The bot's environment without the bot's settings and secrets: the child needs none."""
    return {k: v for k, v in os.environ.items() if not k.startswith("KSB_")}


@dataclass(frozen=True, slots=True)
class Outcome:
    """The report and its chart; or why there is none (``refused``: a reason to show)."""

    ok: bool
    text: str = ""
    chart: bytes | None = None
    refused: str | None = None
    timed_out: bool = False


class Backtests:
    def __init__(
        self,
        *,
        config: str,
        timeout: float = TIMEOUT_SECONDS,
        program: Sequence[str] = (sys.executable, "-m", "ksb.cli"),
    ) -> None:
        self.config = config
        self.timeout = timeout
        self.program = tuple(program)

    async def run(self, strategy: str, symbol: str, timeframe: str, period: str) -> Outcome:
        with tempfile.TemporaryDirectory(prefix="ksb-backtest-") as folder:
            chart = Path(folder) / "equity.png"
            argv = [
                *self.program,
                "--config",
                self.config,
                "--log-level",
                "ERROR",  # the report alone on the standard output
                "backtest",
                strategy,
                symbol,
                timeframe,
                period,
                "--update",
                "--chart",
                str(chart),
            ]
            result = await self._execute(argv)
            if result is None:
                log.warning("backtest_timeout", seconds=self.timeout)
                return Outcome(ok=False, timed_out=True)
            code, out, err = result
            if code == EXIT_OK:
                image = chart.read_bytes() if chart.is_file() else None
                return Outcome(ok=True, text=out.strip(), chart=image)
            return Outcome(ok=False, refused=self._reason(code, out, err))

    async def _execute(self, argv: list[str]) -> tuple[int, str, str] | None:
        """Exit code and outputs of the child; None if it ran out of time (it is killed)."""
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_environment(),
        )
        with suppress(OSError):  # below the engine; not fatal if refused
            os.setpriority(os.PRIO_PROCESS, process.pid, NICE)
        try:
            out, err = await asyncio.wait_for(process.communicate(), self.timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            return None
        except BaseException:  # the bot is stopping: the child goes too
            with suppress(ProcessLookupError):
                process.kill()
            raise
        code = process.returncode if process.returncode is not None else -1
        return code, out.decode(errors="replace"), err.decode(errors="replace")

    def _reason(self, code: int, out: str, err: str) -> str | None:
        """What the user can be told: the command's refusal, or an exchange error."""
        lines = [line.strip() for line in err.splitlines() if line.strip()]
        last = lines[-1] if lines else ""
        if code == EXIT_REFUSED and last.startswith(REFUSED):
            return last.removeprefix(REFUSED)[:REASON_CHARS]
        if last.startswith(EXCHANGE):  # its messages hold no URL, key or signature
            return last[:REASON_CHARS]
        log.error("backtest_failed", code=code, output=out[-2000:], errors=err[-1000:])
        return None
