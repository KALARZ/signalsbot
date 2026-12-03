"""Risk limits in force: the YAML file, plus the changes made from Telegram (/risk).

Changes are stored in ``runtime_settings`` under one key, as a mapping of limit
name to value. Any value above the hard caps of the file is ignored.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from ksb.config.settings import RiskLimits, Settings, effective_limits
from ksb.db.models import RuntimeSetting
from ksb.observability.logging import get_logger

RISK_LIMITS_KEY = "risk_limits"

log = get_logger("risk")


def current_limits(session: Session, settings: Settings) -> RiskLimits:
    row = session.get(RuntimeSetting, RISK_LIMITS_KEY)
    overrides = row.value if row is not None and isinstance(row.value, dict) else {}
    limits, ignored = effective_limits(settings, overrides)
    if ignored:
        log.warning("risk_overrides_ignored", ignored=ignored)
    return limits
