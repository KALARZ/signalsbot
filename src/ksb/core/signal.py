"""Normalized trading signal, schema v1 (see docs/SIGNAL_SPEC.md).

Every source (TradingView webhook, internal strategies, external providers)
must produce exactly this shape. Only stateless checks live here: whether a
signal is a duplicate, stale, on an enabled symbol or acceptable for the venue
is decided later by the Signal Validator and the Risk Manager, which need the
state of the system.

There is deliberately no size field: position size is decided by the Risk
Manager alone, so no source can ask to risk more.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from ksb.core.enums import Action, EntryOrderType, Timeframe
from ksb.core.numbers import canonical_str
from ksb.core.timeutil import ensure_utc

SCHEMA_VERSION: Literal["1"] = "1"
SCHEMA_ID = "urn:kalarz-signals-bot:signal:v1"

MAX_METADATA_KEYS = 32
MAX_METADATA_KEY_LENGTH = 64
MAX_METADATA_BYTES = 2048

SignalId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:/@-]{1,128}$")]
Source = Annotated[
    str, StringConstraints(pattern=r"^(internal|tradingview|provider:[a-z0-9][a-z0-9_-]{0,31})$")
]
StrategyName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
Symbol = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{2,15}/[A-Z0-9]{2,10}$")]
Price = Annotated[Decimal, Field(gt=0, max_digits=38, decimal_places=18)]
TrailingPercent = Annotated[Decimal, Field(gt=0, le=50, decimal_places=6)]
MetadataValue = str | int | float | bool | None

# Cross-field rules that JSON Schema can express, so that external producers
# who validate against the exported schema catch the most common mistakes.
# The remaining rules (stop below price for a buy, etc.) are enforced by the
# model validator below.
_JSON_SCHEMA_RULES: dict[str, Any] = {
    "allOf": [
        {
            "if": {"properties": {"action": {"const": "close"}}, "required": ["action"]},
            "then": {
                "properties": {
                    "stop_loss": {"type": "null"},
                    "take_profit": {"type": "null"},
                    "trailing_stop_pct": {"type": "null"},
                    "order_type": {"const": "market"},
                }
            },
            "else": {
                "required": ["price", "stop_loss"],
                "properties": {
                    "price": {"not": {"type": "null"}},
                    "stop_loss": {"not": {"type": "null"}},
                },
            },
        }
    ]
}


class Signal(BaseModel):
    """A normalized, immutable trading signal."""

    model_config = ConfigDict(
        extra="forbid",  # a typo such as "stoploss" must fail, not pass without a stop
        frozen=True,
        title="KalarzSignal",
        json_schema_extra=_JSON_SCHEMA_RULES,
    )

    schema_version: Literal["1"] = Field(default=SCHEMA_VERSION, description="Format version.")
    signal_id: SignalId = Field(description="Unique id within the source.")
    source: Source = Field(description="'internal', 'tradingview' or 'provider:<name>'.")
    strategy: StrategyName = Field(description="Strategy that produced the signal.")
    symbol: Symbol = Field(description="Unified symbol BASE/QUOTE, e.g. 'BTC/USDC'.")
    action: Action = Field(
        description="buy = open long, sell = open short, close = close the strategy's position."
    )
    order_type: EntryOrderType = Field(
        default=EntryOrderType.MARKET, description="Entry order type."
    )
    price: Price | None = Field(
        default=None, description="Reference (or limit) price. Required for buy and sell."
    )
    stop_loss: Price | None = Field(
        default=None, description="Protective stop price. Required for buy and sell."
    )
    take_profit: Price | None = Field(default=None, description="Optional target price.")
    trailing_stop_pct: TrailingPercent | None = Field(
        default=None, description="Optional trailing stop distance, in percent."
    )
    timeframe: Timeframe = Field(description="Bar size of the strategy.")
    timestamp: AwareDatetime = Field(
        description="When the signal was generated (bar close for strategies). Timezone required."
    )
    expires_at: AwareDatetime | None = Field(
        default=None, description="The signal is void after this instant."
    )
    metadata: dict[str, MetadataValue] = Field(
        default_factory=dict, description="Flat audit data: at most 32 keys and 2 KB."
    )

    @field_validator("timestamp", "expires_at")
    @classmethod
    def _normalize_to_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else ensure_utc(value)

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, value: dict[str, MetadataValue]) -> dict[str, MetadataValue]:
        if len(value) > MAX_METADATA_KEYS:
            raise ValueError(f"metadata has more than {MAX_METADATA_KEYS} keys")
        if any(not 1 <= len(key) <= MAX_METADATA_KEY_LENGTH for key in value):
            raise ValueError(f"metadata keys must be 1-{MAX_METADATA_KEY_LENGTH} characters long")
        try:
            encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
        except ValueError as exc:
            raise ValueError("metadata must not contain NaN or infinite numbers") from exc
        if len(encoded.encode()) > MAX_METADATA_BYTES:
            raise ValueError(f"metadata is larger than {MAX_METADATA_BYTES} bytes")
        return value

    @model_validator(mode="after")
    def _check_consistency(self) -> Signal:
        if self.action == Action.CLOSE:
            self._check_close()
        else:
            self._check_entry()
        if self.expires_at is not None and self.expires_at <= self.timestamp:
            raise ValueError("expires_at must be later than timestamp")
        return self

    def _check_close(self) -> None:
        if (
            self.stop_loss is not None
            or self.take_profit is not None
            or self.trailing_stop_pct is not None
        ):
            raise ValueError(
                "close signals must not carry stop_loss, take_profit or trailing_stop_pct"
            )
        if self.order_type != EntryOrderType.MARKET:
            raise ValueError("close signals are executed at market: order_type must be 'market'")

    def _check_entry(self) -> None:
        if self.price is None:
            raise ValueError(f"{self.action.value} signals require price")
        if self.stop_loss is None:
            raise ValueError(f"{self.action.value} signals require stop_loss (mandatory)")
        is_long = self.action == Action.BUY
        if is_long and not self.stop_loss < self.price:
            raise ValueError("buy: stop_loss must be below price")
        if not is_long and not self.stop_loss > self.price:
            raise ValueError("sell: stop_loss must be above price")
        if self.take_profit is not None:
            if is_long and not self.take_profit > self.price:
                raise ValueError("buy: take_profit must be above price")
            if not is_long and not self.take_profit < self.price:
                raise ValueError("sell: take_profit must be below price")

    @property
    def dedup_key(self) -> str:
        """Key for exact duplicates: same source and same signal_id mean the same signal."""
        return _digest(self.source, self.signal_id)

    @property
    def fingerprint(self) -> str:
        """Key for signals re-sent with a new signal_id but the same content."""
        return _digest(
            self.source,
            self.strategy,
            self.symbol,
            self.action.value,
            self.timeframe.value,
            _text(self.price),
            _text(self.stop_loss),
            _text(self.take_profit),
        )


def make_internal_signal_id(
    strategy: str, symbol: str, timeframe: Timeframe, bar_close: datetime, action: Action
) -> str:
    """Deterministic id for signals of the internal strategy engine.

    Processing the same bar twice (restart, retry) yields the same id, which
    the database then rejects as a duplicate.
    """
    stamp = ensure_utc(bar_close).strftime("%Y%m%dT%H%M%SZ")
    return f"{strategy}:{symbol}:{timeframe.value}:{stamp}:{action.value}"


def signal_json_schema() -> dict[str, Any]:
    """Return the JSON Schema (draft 2020-12) published in schemas/signal.v1.schema.json."""
    schema = Signal.model_json_schema(mode="validation")
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        **schema,
    }


def _text(value: Decimal | None) -> str:
    return "" if value is None else canonical_str(value)


def _digest(*parts: str) -> str:
    # \x1f cannot appear in any validated field, so the join is unambiguous.
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()
