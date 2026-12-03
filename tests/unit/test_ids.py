"""Client order ids: Binance-compatible, parseable without the database, unique."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ksb.core.enums import Mode, OrderRole
from ksb.core.ids import (
    IdRole,
    client_order_id,
    is_entry_order,
    new_ulid,
    order_list_id,
    parse_client_order_id,
)

BINANCE_CLIENT_ID = re.compile(r"^[\.A-Z\:/a-z0-9_-]{1,36}$")
CROCKFORD = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("role", list(OrderRole))
def test_ids_fit_binance_and_round_trip(mode: Mode, role: OrderRole) -> None:
    value = client_order_id(mode, role)
    assert BINANCE_CLIENT_ID.fullmatch(value)
    assert len(value) == 34
    parsed = parse_client_order_id(value)
    assert parsed is not None
    assert parsed.mode is mode
    assert parsed.role.name == role.name


def test_oco_list_and_legs_share_the_ulid() -> None:
    ulid = new_ulid()
    list_id = order_list_id(Mode.LIVE, ulid)
    stop = client_order_id(Mode.LIVE, OrderRole.STOP_LOSS, ulid)
    target = client_order_id(Mode.LIVE, OrderRole.TAKE_PROFIT, ulid)
    assert list_id == f"KSB-L-O-{ulid}"
    assert stop == f"KSB-L-S-{ulid}"
    assert target == f"KSB-L-G-{ulid}"
    parsed = parse_client_order_id(list_id)
    assert parsed is not None
    assert parsed.role is IdRole.ORDER_LIST


@pytest.mark.parametrize(
    "foreign",
    [
        "web_8f3a1b2c",
        "x-KSB-L-E-01JF0000000000000000000000",
        "KSB-L-E-short",
        "KSB-Q-E-" + "0" * 26,
    ],
)
def test_foreign_orders_are_not_ours(foreign: str) -> None:
    assert parse_client_order_id(foreign) is None
    assert not is_entry_order(foreign)


def test_only_entries_are_entry_orders() -> None:
    assert is_entry_order(client_order_id(Mode.LIVE, OrderRole.ENTRY))
    for role in (OrderRole.EXIT, OrderRole.STOP_LOSS, OrderRole.TAKE_PROFIT):
        assert not is_entry_order(client_order_id(Mode.LIVE, role))


def test_ulid_format_order_and_uniqueness() -> None:
    assert CROCKFORD.fullmatch(new_ulid())
    assert new_ulid(timestamp_ms=1) < new_ulid(timestamp_ms=2)
    assert len({new_ulid() for _ in range(10_000)}) == 10_000


def test_invalid_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        new_ulid(timestamp_ms=-1)
    with pytest.raises(ValueError):
        new_ulid(timestamp_ms=1 << 48)
    with pytest.raises(ValueError):
        client_order_id(Mode.LIVE, OrderRole.ENTRY, ulid="not-a-ulid")


def test_overflowing_ulid_is_rejected() -> None:
    # 26 base32 characters hold 130 bits; a ULID has 128, so the first character is 0-7.
    assert new_ulid(timestamp_ms=(1 << 48) - 1).startswith("7")
    overflowing = "8" + "0" * 25
    with pytest.raises(ValueError):
        client_order_id(Mode.LIVE, OrderRole.ENTRY, ulid=overflowing)
    assert parse_client_order_id(f"KSB-L-E-{overflowing}") is None


def test_ids_quoted_in_the_docs_are_valid() -> None:
    docs = Path(__file__).resolve().parents[2] / "docs"
    quoted = {
        match
        for doc in docs.glob("*.md")
        for match in re.findall(r"KSB-[A-Z]-[A-Z]-[0-9A-Z]{26}", doc.read_text(encoding="utf-8"))
    }
    assert quoted, "the docs should show at least one example id"
    for value in quoted:
        assert parse_client_order_id(value) is not None, value
