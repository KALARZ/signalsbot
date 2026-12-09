"""The bot's own strategies. ``KINDS`` maps the ``kind`` of the settings file to a class."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ksb.config.settings import Settings
from ksb.strategies.base import Strategy
from ksb.strategies.breakout import BreakoutDonchianVolume
from ksb.strategies.momentum import MultiTimeframeMomentum
from ksb.strategies.reversion import MeanReversionBbRsi
from ksb.strategies.rotation import RelativeStrengthRotation
from ksb.strategies.trend import TrendEmaAdx

KINDS: dict[str, type[Strategy[Any]]] = {
    cls.kind: cls
    for cls in (
        TrendEmaAdx,
        MeanReversionBbRsi,
        BreakoutDonchianVolume,
        MultiTimeframeMomentum,
        RelativeStrengthRotation,
    )
}


def build_strategy(
    kind: str, params: Mapping[str, Any], *, timeframe: Any, basket: Sequence[str]
) -> Strategy[Any]:
    """A strategy from its kind and parameters. Raises ``ValueError`` (with the reason)."""
    cls = KINDS.get(kind)
    if cls is None:
        raise ValueError(f"unknown strategy kind {kind!r} (known: {', '.join(sorted(KINDS))})")
    return cls.build(params, timeframe=timeframe, basket=basket)


def configured_strategies(settings: Settings) -> dict[str, Strategy[Any]]:
    """The bot's own strategies of the settings file, by name, enabled or not.

    Raises ``ValueError`` naming the strategy whose kind or parameters are wrong.
    """
    built: dict[str, Strategy[Any]] = {}
    for name, configured in settings.strategies.items():
        if configured.kind is None or configured.timeframe is None:
            continue
        basket = configured.symbols or settings.symbols
        try:
            built[name] = build_strategy(
                configured.kind, configured.params, timeframe=configured.timeframe, basket=basket
            )
        except ValueError as exc:  # pydantic's ValidationError included
            raise ValueError(f"strategy {name}: {exc}") from None
    return built
