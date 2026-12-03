"""Column types that keep money and time exact on both PostgreSQL and SQLite."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, Dialect, Integer, Numeric, String
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import TypeDecorator, TypeEngine

from ksb.core.numbers import canonical, decimal_places, integer_digits

DECIMAL_PRECISION = 38
DECIMAL_SCALE = 18
MAX_INTEGER_DIGITS = DECIMAL_PRECISION - DECIMAL_SCALE

JSONType = JSON().with_variant(JSONB(), "postgresql")
# SQLite only auto-increments INTEGER PRIMARY KEY columns.
BigIntId = BigInteger().with_variant(Integer(), "sqlite")


class DecimalType(TypeDecorator[Decimal]):
    """Exact decimal: NUMERIC(38, 18) on PostgreSQL, text on SQLite.

    SQLite has no decimal type and SQLAlchemy would round-trip through float,
    which is not acceptable for prices and quantities. Values that do not fit
    NUMERIC(38, 18) are rejected instead of rounded, on both backends, so that
    development behaves like production. Floats are rejected on purpose: a
    float reaching the persistence layer is a bug upstream.
    """

    impl = Numeric(DECIMAL_PRECISION, DECIMAL_SCALE)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(64))
        return dialect.type_descriptor(Numeric(DECIMAL_PRECISION, DECIMAL_SCALE, asdecimal=True))

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        number = to_storable_decimal(value)
        return format(number, "f") if dialect.name == "sqlite" else number

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        number = value if isinstance(value, Decimal) else Decimal(str(value))
        # PostgreSQL pads to 18 decimals: strip trailing zeros so both backends agree.
        return canonical(number)


def to_storable_decimal(value: Any) -> Decimal:
    """Validate a value for a DecimalType column and return it as ``Decimal``."""
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        raise TypeError(
            f"expected Decimal or int, got {type(value).__name__}: money values must be Decimal"
        )
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("NaN and infinity cannot be stored")
    if decimal_places(number) > DECIMAL_SCALE:
        raise ValueError(f"{number} has more than {DECIMAL_SCALE} decimal places")
    if integer_digits(number) > MAX_INTEGER_DIGITS:
        raise ValueError(f"{number} has more than {MAX_INTEGER_DIGITS} integer digits")
    return number


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC datetime on every backend; naive values are rejected."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"expected datetime, got {type(value).__name__}")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("naive datetime: a timezone is required")
        moment: datetime = value.astimezone(UTC)
        # SQLite stores no offset: keep the UTC wall time and restore the zone on read.
        return moment.replace(tzinfo=None) if dialect.name == "sqlite" else moment

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"unexpected value from the database: {value!r}")
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def str_enum(enum_cls: type[StrEnum], name: str) -> SAEnum:
    """Enum stored as its string value, guarded by a CHECK constraint.

    Plain VARCHAR + CHECK instead of a native PostgreSQL enum: much easier to
    evolve with migrations, and it behaves the same on SQLite.
    """
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )
