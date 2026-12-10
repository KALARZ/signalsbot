"""The pre-live check of the API key, on answers shaped like Binance's documented one."""

from __future__ import annotations

from typing import Any

import pytest

from ksb.execution.adapters.base import ExchangeUnavailable
from ksb.runtime import key_permissions
from ksb.runtime.errors import StartupRefused

#: Binance's documented example, with the permissions the bot needs and nothing else.
SAFE: dict[str, Any] = {
    "ipRestrict": True,
    "createTime": 1623840271000,
    "enableReading": True,
    "enableWithdrawals": False,
    "enableInternalTransfer": False,
    "enableMargin": False,
    "enableFutures": False,
    "permitsUniversalTransfer": False,
    "enableVanillaOptions": False,
    "enableFixApiTrade": False,
    "enableFixReadOnly": True,
    "enableSpotAndMarginTrading": True,
    "enablePortfolioMarginTrading": False,
}


class Source:
    def __init__(self, answer: dict[str, Any] | Exception) -> None:
        self.answer = answer

    def fetch_key_permissions(self) -> dict[str, Any]:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_a_key_that_reads_and_trades_spot_from_one_ip_passes() -> None:
    assert key_permissions.problems(SAFE) == []
    key_permissions.check(Source(SAFE))
    # FIX trading is spot trading by another protocol: allowed.
    assert key_permissions.problems({**SAFE, "enableFixApiTrade": True}) == []


@pytest.mark.parametrize(
    ("field", "words"),
    [
        ("enableWithdrawals", "prelievi"),
        ("enableInternalTransfer", "sub-account"),
        ("permitsUniversalTransfer", "trasferimenti universali"),
        ("enableMargin", "margine"),
        ("enableFutures", "futures"),
        ("enableVanillaOptions", "opzioni"),
        ("enablePortfolioMarginTrading", "portfolio margin"),
        ("enableSomethingNew", "enableSomethingNew"),  # added by Binance later: refused
    ],
)
def test_every_permission_the_bot_does_not_need_is_refused(field: str, words: str) -> None:
    [problem] = key_permissions.problems({**SAFE, field: True})

    assert words in problem
    assert "Enable Reading" in problem and "Enable Spot & Margin Trading" in problem
    with pytest.raises(StartupRefused, match="non sicura per il live"):
        key_permissions.check(Source({**SAFE, field: True}))


def test_a_key_usable_from_any_ip_is_refused() -> None:
    [problem] = key_permissions.problems({**SAFE, "ipRestrict": False})

    assert "qualsiasi indirizzo IP" in problem and "trusted IPs" in problem


@pytest.mark.parametrize("field", ["enableReading", "enableSpotAndMarginTrading"])
def test_a_key_without_what_the_bot_needs_is_refused(field: str) -> None:
    [problem] = key_permissions.problems({**SAFE, field: False})

    assert "che al bot serve" in problem


@pytest.mark.parametrize(
    "field", ["ipRestrict", "enableWithdrawals", "enableReading", "enableSpotAndMarginTrading"]
)
def test_the_permissions_that_matter_most_must_be_stated(field: str) -> None:
    answer = {k: v for k, v in SAFE.items() if k != field}

    [problem] = key_permissions.problems(answer)

    assert field in problem and "non ha indicato" in problem
    assert key_permissions.problems({**SAFE, field: "false"}) != []  # not a boolean


def test_the_other_permissions_may_be_missing() -> None:
    answer = {k: v for k, v in SAFE.items() if k in key_permissions.STATED}

    assert key_permissions.problems(answer) == []


def test_every_problem_is_listed_at_once() -> None:
    answer = {**SAFE, "enableWithdrawals": True, "enableFutures": True, "ipRestrict": False}

    problems = key_permissions.problems(answer)

    assert len(problems) == 2
    assert "prelievi, futures" in problems[0]


def test_when_binance_cannot_be_asked_the_caller_decides() -> None:
    with pytest.raises(ExchangeUnavailable):
        key_permissions.check(Source(ExchangeUnavailable("Binance HTTP 503")))
