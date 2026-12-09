"""Signal Validator: each check of §5.2, in order, on both databases."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from ksb.config.settings import SourceSettings, StrategySettings
from ksb.db.models import SignalRecord
from ksb.execution.adapters.base import Quote
from ksb.validation.strategies import (
    set_strategy_enabled,
    strategy_enabled,
    strategy_overrides,
)
from ksb.validation.validator import SignalValidator, Verdict
from tests.support import factories
from tests.support.factories import BTC, rules
from tests.support.world import MODE, World

D = Decimal
MARKET = "market"


def _check(world: World, record_id: int, quote: Quote | str | None = MARKET) -> Verdict:
    with world.db.transaction() as s:
        record = s.get_one(SignalRecord, record_id)
        current = world.exchange.fetch_quote(record.symbol) if quote == MARKET else quote
        assert current is None or isinstance(current, Quote)
        return world.validator.check(s, record, current)


def _validator(world: World, **settings: Any) -> SignalValidator:
    return SignalValidator(
        settings=factories.settings(**settings), rules=world.rules, mode=MODE, clock=world.clock
    )


def test_a_fresh_signal_within_the_rules_is_accepted(world: World) -> None:
    assert _check(world, world.store_signal()) == Verdict(valid=True)


# ---------------------------------------------------------------------- enablement


@pytest.mark.parametrize(
    ("signal", "code"),
    [
        ({"source": "tradingview"}, "source_disabled"),  # off unless configured
        ({"source": "provider:acme"}, "source_disabled"),
        ({"strategy": "momentum"}, "strategy_unknown"),
        ({"symbol": "SOL/USDC"}, "symbol_not_allowed"),
        ({"timeframe": "15m"}, "timeframe_not_allowed"),
    ],
)
def test_signals_outside_the_configuration_are_rejected(
    world: World, signal: dict[str, Any], code: str
) -> None:
    verdict = _check(world, world.store_signal(**signal), quote=None)

    assert (verdict.valid, verdict.code) == (False, code)


def test_a_disabled_strategy_cannot_open_but_can_still_close(world: World) -> None:
    validator = _validator(world, strategies={"trend": StrategySettings(enabled=False)})
    entry, close = world.store_signal(), world.store_signal(action="close")

    with world.db.transaction() as s:
        assert validator.check(s, s.get_one(SignalRecord, entry), None).code == (
            "strategy_disabled"
        )
        assert validator.check(s, s.get_one(SignalRecord, close), None).valid


def test_a_strategy_only_takes_signals_from_its_own_sources(world: World) -> None:
    validator = _validator(
        world,
        sources={
            "internal": SourceSettings(enabled=True, max_age_seconds=300),
            "tradingview": SourceSettings(enabled=True, max_age_seconds=120),
        },
    )
    record_id = world.store_signal(source="tradingview", action="close")

    with world.db.transaction() as s:
        verdict = validator.check(s, s.get_one(SignalRecord, record_id), None)

    assert verdict.code == "source_not_allowed"  # "trend" accepts "internal" only


def test_a_symbol_the_exchange_has_halted_is_rejected(world: World) -> None:
    world.rules._rules[BTC] = rules(BTC, trading=False)

    assert _check(world, world.store_signal()).code == "symbol_not_tradeable"


# ---------------------------------------------------------------------- freshness


@pytest.mark.parametrize(
    ("age", "valid", "code"),
    [
        (299, True, ""),
        (301, False, "stale"),  # internal signals: 300 s at most
        (-4, True, ""),
        (-6, False, "future"),  # 5 s of clock tolerance
    ],
)
def test_freshness(world: World, age: float, valid: bool, code: str) -> None:
    verdict = _check(world, world.store_signal(age=age))

    assert (verdict.valid, verdict.code) == (valid, code)


def test_an_expired_signal_is_rejected(world: World) -> None:
    record_id = world.store_signal(age=120, expires_in=timedelta(seconds=60))

    assert _check(world, record_id).code == "expired"


# ---------------------------------------------------------------------- duplicates


def test_same_content_with_a_new_id_within_the_bar_is_a_duplicate(world: World) -> None:
    first = world.store_signal(signal_id="acme-1")
    again = world.store_signal(signal_id="acme-2")

    assert _check(world, first).valid
    assert _check(world, again).code == "duplicate"


def test_same_content_one_bar_later_is_a_new_signal(world: World) -> None:
    first = world.store_signal(signal_id="acme-1")
    with world.db.transaction() as s:  # received one 4h bar (and a second) earlier
        s.get_one(SignalRecord, first).received_at -= timedelta(hours=4, seconds=1)

    assert _check(world, world.store_signal(signal_id="acme-2")).valid


def test_an_internal_close_sent_again_within_the_bar_is_not_a_duplicate(world: World) -> None:
    # The strategy engine retrying a close that did not happen (ids are per bar).
    first = world.store_signal(signal_id="trend:BTC/USDC:4h:20261203T080000Z:close", action="close")
    again = world.store_signal(signal_id="trend:BTC/USDC:4h:20261203T120000Z:close", action="close")

    assert _check(world, first).valid
    assert _check(world, again).valid


def test_a_close_from_a_provider_sent_again_within_the_bar_is_a_duplicate(world: World) -> None:
    # It could close a position opened in between by a newer signal.
    validator = _validator(
        world,
        sources={"tradingview": SourceSettings(enabled=True, max_age_seconds=120)},
        strategies={"trend": StrategySettings(enabled=True, sources=["tradingview"])},
    )
    first = world.store_signal(source="tradingview", action="close", signal_id="tv-1")
    again = world.store_signal(source="tradingview", action="close", signal_id="tv-2")

    with world.db.transaction() as s:
        assert validator.check(s, s.get_one(SignalRecord, first), None).valid
        verdict = validator.check(s, s.get_one(SignalRecord, again), None)
    assert verdict.code == "duplicate"


# ---------------------------------------------------------------------- prices


@pytest.mark.parametrize(
    ("stop", "code"),
    [
        ("89800", "stop_too_close"),  # 0.22% from the price: minimum 0.3%
        ("72000", "stop_too_far"),  # 20.0% is still fine...
        ("71999.99", "stop_too_far"),  # ...just beyond it is not
    ],
)
def test_stop_distance_must_be_within_range(world: World, stop: str, code: str) -> None:
    verdict = _check(world, world.store_signal(stop_loss=stop))

    assert verdict.valid is (stop == "72000")
    if not verdict.valid:
        assert verdict.code == code


@pytest.mark.parametrize(("ask", "valid"), [("90450", True), ("90451", False), ("89549", False)])
def test_price_drift_beyond_a_quarter_of_the_stop_distance_is_rejected(
    world: World, ask: str, valid: bool
) -> None:
    # Price 90000, stop 88200: the market may have moved 450 either way.
    world.exchange.set_quote(BTC, D(ask) - 10, D(ask))

    verdict = _check(world, world.store_signal())

    assert verdict.valid is valid
    if not valid:
        assert verdict.code == "price_drift"
        assert verdict.detail == (
            "prezzo del segnale troppo lontano dal mercato: segnale 90.000,00, "
            f"mercato {'90.451,00' if ask == '90451' else '89.549,00'}; scarto massimo 450,00"
        )


def test_without_a_price_the_signal_waits_for_the_next_pass(world: World) -> None:
    verdict = _check(world, world.store_signal(), quote=None)

    assert (verdict.valid, verdict.retry) == (False, True)


# ---------------------------------------------------------------------- /strategies


def test_a_strategy_switched_off_from_telegram_stops_entries_but_not_closes(
    world: World,
) -> None:
    with world.db.transaction() as s:
        set_strategy_enabled(s, world.settings, "trend", False, actor="telegram:1")

    entry = _check(world, world.store_signal())
    close = _check(world, world.store_signal(action="close"), quote=None)

    assert (entry.valid, entry.code) == (False, "strategy_disabled")
    assert close.valid


def test_a_strategy_off_in_the_file_can_be_switched_on_and_back(world: World) -> None:
    settings = factories.settings(strategies={"trend": StrategySettings(enabled=False)})
    with world.db.transaction() as s:
        set_strategy_enabled(s, settings, "trend", True, actor="telegram:1")
        assert strategy_enabled(s, settings, "trend")
        set_strategy_enabled(s, settings, "trend", False, actor="telegram:1")
        assert strategy_overrides(s) == {}  # back to the file: nothing stored


def test_telegram_cannot_create_a_strategy(world: World) -> None:
    with world.db.transaction() as s, pytest.raises(ValueError, match="not configured"):
        set_strategy_enabled(s, world.settings, "momentum", True, actor="telegram:1")
