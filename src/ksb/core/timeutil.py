"""Time helpers. The whole system works in UTC; local time is for display only."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Protocol


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    """Return ``value`` converted to UTC, rejecting naive datetimes.

    A naive datetime does not identify an instant: accepting one would silently
    shift timestamps by the offset of whatever machine produced it.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime: a timezone is required")
    return value.astimezone(UTC)


def from_millis(value: int | str) -> datetime:
    """Convert an exchange timestamp in milliseconds to a UTC datetime."""
    return datetime.fromtimestamp(int(value) / 1000, tz=UTC)


class Clock(Protocol):
    """Source of time. Injected everywhere a decision depends on time, so tests control it."""

    def now(self) -> datetime:
        """Current time, timezone-aware UTC."""
        ...

    def sleep(self, seconds: float) -> None:
        """Wait for ``seconds``."""
        ...


class SystemClock:
    """The real clock."""

    def now(self) -> datetime:
        return utcnow()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)
