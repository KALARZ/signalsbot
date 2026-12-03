"""Client order ids: ``KSB-<mode>-<role>-<ULID>`` (34 characters).

The id is generated once, saved with the order *before* the order is sent, and
used to look the order up on the exchange when a response is lost. It fits
Binance's ``newClientOrderId`` rule (``^[.A-Z:/a-z0-9_-]{1,36}$``).

Mode and role can be read from the exchange alone: the guardian tells entry
orders (cancelled by the kill switch) from protective orders (kept) even when
the database is unavailable. Orders without the ``KSB-`` prefix were not
created by the bot and are never touched.
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass
from enum import StrEnum

from ksb.core.enums import Mode, OrderRole

PREFIX = "KSB"
ULID_LENGTH = 26
_CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
# A ULID is 128 bits in 26 base32 characters (130 bits): the first one is at most 7.
_ID_PATTERN = re.compile(r"^KSB-([PTL])-([EXSGO])-([0-7][0-9A-HJKMNP-TV-Z]{25})$")


class IdRole(StrEnum):
    """Role code embedded in the id; ``ORDER_LIST`` identifies an OCO list."""

    ENTRY = "E"
    EXIT = "X"
    STOP_LOSS = "S"
    TAKE_PROFIT = "G"
    ORDER_LIST = "O"


_MODE_CODES: dict[Mode, str] = {Mode.PAPER: "P", Mode.TESTNET: "T", Mode.LIVE: "L"}
_MODES_BY_CODE: dict[str, Mode] = {code: mode for mode, code in _MODE_CODES.items()}
_ROLE_CODES: dict[OrderRole, IdRole] = {
    OrderRole.ENTRY: IdRole.ENTRY,
    OrderRole.EXIT: IdRole.EXIT,
    OrderRole.STOP_LOSS: IdRole.STOP_LOSS,
    OrderRole.TAKE_PROFIT: IdRole.TAKE_PROFIT,
}


@dataclass(frozen=True, slots=True)
class ParsedClientOrderId:
    mode: Mode
    role: IdRole
    ulid: str


def new_ulid(timestamp_ms: int | None = None) -> str:
    """Return a ULID: 48-bit millisecond timestamp + 80 random bits, Crockford base32."""
    millis = time.time_ns() // 1_000_000 if timestamp_ms is None else timestamp_ms
    if not 0 <= millis < 1 << 48:
        raise ValueError("timestamp out of ULID range")
    value = (millis << 80) | secrets.randbits(80)
    chars = []
    for _ in range(ULID_LENGTH):
        chars.append(_CROCKFORD32[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def client_order_id(mode: Mode, role: OrderRole, ulid: str | None = None) -> str:
    """Build the id of a single order (entry, exit, stop-loss or take-profit leg)."""
    return _build(mode, _ROLE_CODES[role], ulid)


def order_list_id(mode: Mode, ulid: str) -> str:
    """Build the id of an OCO list. Its two legs reuse the same ULID."""
    return _build(mode, IdRole.ORDER_LIST, ulid)


def parse_client_order_id(value: str) -> ParsedClientOrderId | None:
    """Parse one of our ids; return ``None`` for orders the bot did not create."""
    match = _ID_PATTERN.fullmatch(value)
    if match is None:
        return None
    mode_code, role_code, ulid = match.groups()
    return ParsedClientOrderId(_MODES_BY_CODE[mode_code], IdRole(role_code), ulid)


def is_entry_order(value: str) -> bool:
    """True for the bot's entry orders: the only orders the kill switch cancels."""
    parsed = parse_client_order_id(value)
    return parsed is not None and parsed.role is IdRole.ENTRY


def _build(mode: Mode, role: IdRole, ulid: str | None) -> str:
    value = f"{PREFIX}-{_MODE_CODES[mode]}-{role.value}-{new_ulid() if ulid is None else ulid}"
    if _ID_PATTERN.fullmatch(value) is None:
        raise ValueError(f"invalid ULID in client order id: {ulid!r}")
    return value
