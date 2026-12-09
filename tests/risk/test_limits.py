"""Risk limits in force: the file, plus the changes made from Telegram within the hard caps."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from ksb.db.models import RuntimeSetting
from ksb.risk.limits import RISK_LIMITS_KEY, current_limits, set_limit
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


def test_a_limit_changed_from_telegram_applies_within_the_caps(session: Session) -> None:
    settings = factories.settings()

    limits = set_limit(session, settings, "risk_per_trade_pct", "0.5", actor="telegram:1")

    assert limits.risk_per_trade_pct == D("0.5")
    assert current_limits(session, settings).risk_per_trade_pct == D("0.5")
    row = session.get_one(RuntimeSetting, RISK_LIMITS_KEY)
    assert (row.value, row.updated_by) == ({"risk_per_trade_pct": "0.5"}, "telegram:1")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("risk_per_trade_pct", "2.5"),  # hard cap 2
        ("risk_per_trade_pct", "0"),
        ("max_open_positions", "2.5"),
        ("max_open_positions", "abc"),
    ],
)
def test_a_value_outside_the_caps_is_refused_with_the_reason(
    session: Session, key: str, value: str
) -> None:
    settings = factories.settings()

    with pytest.raises(ValueError, match=key):
        set_limit(session, settings, key, value, actor="telegram:1")

    assert current_limits(session, settings) == settings.risk_limits


def test_going_back_to_the_file_value_removes_the_change(session: Session) -> None:
    settings = factories.settings()
    set_limit(session, settings, "max_open_positions", "3", actor="telegram:1")

    set_limit(session, settings, "max_open_positions", "5", actor="telegram:1")

    assert session.get_one(RuntimeSetting, RISK_LIMITS_KEY).value == {}
