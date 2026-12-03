"""Risk limits in force: the file, plus the changes made from Telegram within the hard caps."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.orm import Session

from ksb.db.models import RuntimeSetting
from ksb.risk.limits import RISK_LIMITS_KEY, current_limits
from tests.support import factories

D = Decimal


def test_without_changes_the_file_limits_apply(session: Session) -> None:
    settings = factories.settings()

    assert current_limits(session, settings) == settings.risk_limits


def test_changes_within_the_caps_apply_and_those_above_are_ignored(session: Session) -> None:
    settings = factories.settings()
    session.add(
        RuntimeSetting(
            key=RISK_LIMITS_KEY,
            value={"risk_per_trade_pct": "0.5", "max_open_risk_pct": "99"},
            updated_by="telegram:1",
        )
    )
    session.flush()

    limits = current_limits(session, settings)

    assert limits.risk_per_trade_pct == D("0.5")
    assert limits.max_open_risk_pct == settings.risk_limits.max_open_risk_pct
