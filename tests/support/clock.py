"""A clock the tests control: ``sleep`` advances time instantly."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

START = datetime(2026, 12, 3, 8, 0, 5, tzinfo=UTC)


class FakeClock:
    def __init__(self, start: datetime = START) -> None:
        self.current = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)
