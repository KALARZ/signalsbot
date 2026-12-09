"""Strategies switched on and off from Telegram (/strategies), over the settings file.

Stored in ``runtime_settings`` under one key, as a mapping of strategy name to on/off,
and only while the choice differs from the file: switching a strategy back to what
the file says removes the entry, so a later change of the file applies again. Only
strategies configured in the file exist: Telegram cannot create one.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from ksb.config.settings import Settings
from ksb.db.models import RuntimeSetting

STRATEGIES_KEY = "strategies"


def strategy_overrides(session: Session) -> dict[str, bool]:
    row = session.get(RuntimeSetting, STRATEGIES_KEY)
    value: Any = row.value if row is not None else None
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, bool)}


def strategy_enabled(session: Session, settings: Settings, name: str) -> bool:
    """On or off now. False for a strategy the file does not configure."""
    strategy = settings.strategy(name)
    if strategy is None:
        return False
    return strategy_overrides(session).get(name, strategy.enabled)


def set_strategy_enabled(
    session: Session, settings: Settings, name: str, enabled: bool, *, actor: str
) -> None:
    strategy = settings.strategy(name)
    if strategy is None:
        raise ValueError(f"strategy {name} is not configured")
    overrides = strategy_overrides(session)
    if enabled == strategy.enabled:
        overrides.pop(name, None)
    else:
        overrides[name] = enabled
    row = session.get(RuntimeSetting, STRATEGIES_KEY)
    if row is None:
        row = RuntimeSetting(key=STRATEGIES_KEY)
        session.add(row)
    row.value = overrides
    row.updated_by = actor
