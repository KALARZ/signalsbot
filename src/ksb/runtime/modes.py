"""What every process agrees on about the modes: the venue of each."""

from __future__ import annotations

from ksb.core.enums import Mode
from ksb.execution.adapters import binance, paper


def venue_name(mode: Mode) -> str:
    """The venue of the bot's positions and orders in ``mode``: engine and guardian agree."""
    return paper.VENUE if mode is Mode.PAPER else binance.VENUE
