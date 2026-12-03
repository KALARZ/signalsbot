"""Normalized signal v1: stateless validation, normalization and derived keys."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from ksb.core.enums import Action, EntryOrderType, Timeframe
from ksb.core.signal import Signal, make_internal_signal_id

DROP = object()
BAR_CLOSE = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)


def payload(**overrides: Any) -> dict[str, Any]:
    """A valid buy signal; pass ``field=DROP`` to remove a field."""
    base: dict[str, Any] = {
        "signal_id": "trend_ema_adx:BTC/USDC:4h:20261203T080000Z:buy",
        "source": "internal",
        "strategy": "trend_ema_adx",
        "symbol": "BTC/USDC",
        "action": "buy",
        "price": "90000.10",
        "stop_loss": "88200",
        "take_profit": "93600",
        "timeframe": "4h",
        "timestamp": "2026-12-03T08:00:00Z",
    }
    base.update(overrides)
    return {key: value for key, value in base.items() if value is not DROP}


def close_payload(**overrides: Any) -> dict[str, Any]:
    return payload(
        **{
            "action": "close",
            "signal_id": "trend_ema_adx:BTC/USDC:4h:20261205T120000Z:close",
            "price": DROP,
            "stop_loss": DROP,
            "take_profit": DROP,
            **overrides,
        }
    )


def test_valid_buy_is_parsed_with_exact_decimals_and_defaults() -> None:
    signal = Signal.model_validate(payload())
    assert signal.price == Decimal("90000.10")
    assert signal.stop_loss == Decimal("88200")
    assert signal.order_type is EntryOrderType.MARKET
    assert signal.schema_version == "1"
    assert signal.timestamp == BAR_CLOSE


def test_timestamp_with_offset_is_converted_to_utc() -> None:
    signal = Signal.model_validate(payload(timestamp="2026-12-03T09:00:00+01:00"))
    assert signal.timestamp == BAR_CLOSE
    assert signal.timestamp.utcoffset() == timedelta(0)


def test_naive_timestamp_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(timestamp="2026-12-03T08:00:00"))


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"stop_loss": "90500"}, "stop above price"),
        ({"stop_loss": "90000.10"}, "stop equal to price"),
        ({"take_profit": "89000"}, "target below price"),
        ({"stop_loss": DROP}, "missing stop"),
        ({"stop_loss": None}, "null stop"),
        ({"price": DROP}, "missing price"),
        ({"price": "0"}, "zero price"),
        ({"stop_loss": "-1"}, "negative stop"),
        ({"price": "NaN"}, "NaN price"),
        ({"price": "Infinity"}, "infinite price"),
        ({"price": "1." + "1" * 19}, "more than 18 decimal places"),
        ({"action": "sell"}, "sell with long geometry"),
    ],
)
def test_inconsistent_entries_are_rejected(overrides: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(**overrides))


def test_sell_with_short_geometry_is_valid_format() -> None:
    # The format is venue-agnostic; the Risk Manager rejects shorts on spot.
    signal = Signal.model_validate(
        payload(action="sell", price="90000", stop_loss="91800", take_profit="86400")
    )
    assert signal.action is Action.SELL


def test_valid_close() -> None:
    signal = Signal.model_validate(close_payload())
    assert signal.action is Action.CLOSE
    assert signal.price is None
    assert signal.stop_loss is None


@pytest.mark.parametrize(
    "overrides",
    [{"stop_loss": "88000"}, {"take_profit": "95000"}, {"trailing_stop_pct": "2"}],
)
def test_close_must_not_carry_protective_levels(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(close_payload(**overrides))


def test_close_must_be_market() -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(close_payload(order_type="limit"))


def test_unknown_field_is_rejected() -> None:
    # A typo must fail loudly instead of producing a signal without a stop.
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(stop_loss=DROP, stoploss="88200"))


@pytest.mark.parametrize("symbol", ["btc/usdc", "BTCUSDC", "BTC-USDC", "BTC/", "/USDC"])
def test_bad_symbol_is_rejected(symbol: str) -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(symbol=symbol))


def test_symbol_starting_with_digit_is_accepted() -> None:
    assert Signal.model_validate(payload(symbol="1INCH/USDC")).symbol == "1INCH/USDC"


@pytest.mark.parametrize("source", ["provider:my-signals", "tradingview", "internal"])
def test_valid_sources(source: str) -> None:
    assert Signal.model_validate(payload(source=source)).source == source


@pytest.mark.parametrize("source", ["provider:", "Provider:x", "telegram", "provider:-x"])
def test_invalid_sources(source: str) -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(source=source))


def test_unknown_timeframe_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(timeframe="3h"))


def test_expiry_must_follow_timestamp() -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(expires_at="2026-12-03T07:59:59Z"))
    later = Signal.model_validate(payload(expires_at="2026-12-03T08:10:00Z"))
    assert later.expires_at == BAR_CLOSE + timedelta(minutes=10)


@pytest.mark.parametrize(
    "metadata",
    [
        {f"k{i}": i for i in range(33)},  # too many keys
        {"blob": "x" * 2100},  # too large
        {"nested": {"a": 1}},  # not flat
        {"": 1},  # empty key
        {"ratio": float("nan")},  # not valid JSON
    ],
)
def test_bad_metadata_is_rejected(metadata: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Signal.model_validate(payload(metadata=metadata))


def test_signal_is_immutable() -> None:
    signal = Signal.model_validate(payload())
    with pytest.raises(ValidationError):
        signal.price = Decimal("1")  # type: ignore[misc]


def test_dedup_key_depends_only_on_source_and_id() -> None:
    first = Signal.model_validate(payload())
    same_id_other_content = Signal.model_validate(payload(stop_loss="87000"))
    other_source = Signal.model_validate(payload(source="tradingview"))
    assert first.dedup_key == same_id_other_content.dedup_key
    assert first.dedup_key != other_source.dedup_key


def test_fingerprint_ignores_id_and_trailing_zeros_but_not_levels() -> None:
    first = Signal.model_validate(payload())
    resent = Signal.model_validate(payload(signal_id="resent-42", price="90000.1000"))
    moved_stop = Signal.model_validate(payload(stop_loss="88100"))
    assert first.fingerprint == resent.fingerprint
    assert first.fingerprint != moved_stop.fingerprint


def test_json_round_trip_keeps_decimals_exact_and_serializes_them_as_strings() -> None:
    signal = Signal.model_validate(payload(metadata={"adx": 27.4, "trend": "up"}))
    encoded = signal.model_dump_json()
    assert json.loads(encoded)["price"] == "90000.10"
    assert Signal.model_validate_json(encoded) == signal


def test_json_number_price_is_parsed_exactly() -> None:
    # 0.3 and 0.1 are not exact in binary floating point: they must still arrive exact.
    data = payload(take_profit=DROP)
    data.update(price=0.3, stop_loss=0.1)
    signal = Signal.model_validate_json(json.dumps(data))
    assert signal.price == Decimal("0.3")
    assert signal.stop_loss == Decimal("0.1")


def test_internal_signal_id_is_deterministic_and_valid() -> None:
    first = make_internal_signal_id(
        "trend_ema_adx", "BTC/USDC", Timeframe.H4, BAR_CLOSE, Action.BUY
    )
    again = make_internal_signal_id(
        "trend_ema_adx",
        "BTC/USDC",
        Timeframe.H4,
        BAR_CLOSE.astimezone(timezone(timedelta(hours=1))),
        Action.BUY,
    )
    assert first == again == "trend_ema_adx:BTC/USDC:4h:20261203T080000Z:buy"
    assert Signal.model_validate(payload(signal_id=first)).signal_id == first


def test_internal_signal_id_rejects_naive_bar_close() -> None:
    with pytest.raises(ValueError, match="naive"):
        make_internal_signal_id(
            "trend_ema_adx",
            "BTC/USDC",
            Timeframe.H4,
            datetime(2026, 12, 3, 8, 0),  # noqa: DTZ001 - naive on purpose
            Action.BUY,
        )
