"""What every process agrees on about the modes: the venue of each, and live refused for now."""

from __future__ import annotations

from ksb.core.enums import Mode
from ksb.execution.adapters import binance, paper

LIVE_REFUSED = "la modalità live si abilita solo dopo i controlli pre-live (Fase 5)"


def venue_name(mode: Mode) -> str:
    """The venue of the bot's positions and orders in ``mode``: engine and guardian agree."""
    return paper.VENUE if mode is Mode.PAPER else binance.VENUE
