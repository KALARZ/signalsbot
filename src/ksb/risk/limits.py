"""Risk limits in force: the YAML file, plus the changes made from Telegram (/risk).

Changes are stored in ``runtime_settings`` under one key, as a mapping of limit
name to value. Any value above the hard caps of the file is ignored.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from ksb.config.settings import RiskLimits, Settings, effective_limits
from ksb.db.models import RuntimeSetting
from ksb.observability.logging import get_logger

RISK_LIMITS_KEY = "risk_limits"

log = get_logger("risk")


def limit_overrides(session: Session) -> dict[str, Any]:
    row = session.get(RuntimeSetting, RISK_LIMITS_KEY)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def current_limits(session: Session, settings: Settings) -> RiskLimits:
    limits, ignored = effective_limits(settings, limit_overrides(session))
    if ignored:
        log.warning("risk_overrides_ignored", ignored=ignored)
    return limits


def set_limit(
    session: Session, settings: Settings, key: str, value: str, *, actor: str
) -> RiskLimits:
    """Change one limit from Telegram, within the hard caps. Returns the limits in force.

    ``value`` is the text of a number. Setting the value of the file removes the change.
    Raises ``ValueError`` (with the reason) when the value is not accepted.
    """
    overrides = limit_overrides(session)
    candidate = {**overrides, key: value}
    limits, ignored = effective_limits(settings, candidate)
    rejected = [reason for reason in ignored if reason.startswith(f"{key}:")]
    if rejected:
        raise ValueError(rejected[0])
    if getattr(limits, key) == getattr(settings.risk_limits, key):
        candidate.pop(key)
    else:
        candidate[key] = str(getattr(limits, key))
    row = session.get(RuntimeSetting, RISK_LIMITS_KEY)
    if row is None:
        row = RuntimeSetting(key=RISK_LIMITS_KEY)
        session.add(row)
    row.value = candidate
    row.updated_by = actor
    return limits
