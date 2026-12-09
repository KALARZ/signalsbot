"""Ingestion: TradingView's format, sender authentication, saving each signal exactly once."""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ksb.core.enums import Action, Mode, Timeframe
from ksb.db.models import Notification, SignalRecord
from ksb.db.session import Database
from ksb.ingestion import tradingview
from ksb.ingestion.auth import Unauthorized, secret_matches, signature_matches
from ksb.ingestion.providers import NativeV1
from ksb.ingestion.store import store_signal
from tests.support import factories
from tests.support.clock import FakeClock

SECRET = SecretStr("s3cret")


def _alert(**overrides: Any) -> dict[str, Any]:
    alert: dict[str, Any] = {
        "secret": "s3cret",
        "signal_id": "a-1",
        "strategy": "trend",
        "symbol": "BINANCE:ETHUSDC",
        "action": "buy",
        "price": "3000",
        "stop_loss": "2900",
        "timeframe": "60",
        "timestamp": "2026-12-03T08:00:00Z",
    }
    alert.update(overrides)
    return alert


def _parse(alert: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    return tradingview.parse(alert, secret=SECRET, quote_asset="USDC")


# ---------------------------------------------------------------------- TradingView


@pytest.mark.parametrize("ticker", ["BINANCE:ETHUSDC", "ethusdc", "ETH/USDC", " BINANCE:ETHUSDC "])
def test_tickers_become_unified_symbols(ticker: str) -> None:
    signal, _ = _parse(_alert(symbol=ticker))

    assert signal.symbol == "ETH/USDC"


@pytest.mark.parametrize("ticker", ["BINANCE:ETHUSDT", "USDC", "BINANCE:ETHUSDC.P", 42])
def test_tickers_in_another_quote_or_format_are_invalid(ticker: object) -> None:
    with pytest.raises(ValidationError):
        _parse(_alert(symbol=ticker))


@pytest.mark.parametrize(
    ("interval", "expected"), [("60", "1h"), ("240", "4h"), ("D", "1d"), ("1h", "1h")]
)
def test_tradingview_intervals_become_timeframes(interval: str, expected: str) -> None:
    signal, _ = _parse(_alert(timeframe=interval))

    assert signal.timeframe == Timeframe(expected)


def test_the_secret_is_checked_before_anything_else() -> None:
    # A wrong secret with a broken payload is "unauthorized", not "invalid": no details leak.
    with pytest.raises(Unauthorized):
        _parse(_alert(secret="nope", symbol="???", price="-1"))


def test_the_secret_is_removed_and_the_payload_left_untouched() -> None:
    alert = _alert(action="sell", stop_loss="2900")

    signal, stored = _parse(alert)

    assert "secret" not in stored and stored["action"] == "sell"  # as received, for the audit
    assert alert["secret"] == "s3cret"  # the caller's dict is not modified
    assert (signal.action, signal.stop_loss) == (Action.CLOSE, None)


def test_a_provider_cannot_pass_itself_off_as_another_source() -> None:
    body = _alert(symbol="ETH/USDC", timeframe="1h", source="tradingview")
    del body["secret"]

    signal = NativeV1().parse(body, "provider:acme")

    assert signal.source == "provider:acme"


# ---------------------------------------------------------------------- authentication


def test_secrets_must_match_exactly() -> None:
    assert secret_matches("s3cret", SECRET)
    for wrong in ("s3cre", "s3cret ", "S3CRET", "", None, 0, ["s3cret"]):
        assert not secret_matches(wrong, SECRET)


def test_signatures_cover_the_exact_body() -> None:
    body = b'{"signal_id": "x"}'
    good = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()

    assert signature_matches(body, good, SECRET)
    assert signature_matches(body, good.upper(), SECRET)
    assert not signature_matches(body + b" ", good, SECRET)
    assert not signature_matches(body, good, SecretStr("other"))
    for wrong in (None, "", good[:-2], "sha256=" + good):
        assert not signature_matches(body, wrong, SECRET)


# ---------------------------------------------------------------------- storage


@pytest.fixture
def db(engine: Engine) -> Database:
    database = Database(engine)
    database.create_schema()
    return database


def _records(db: Database) -> list[SignalRecord]:
    with db.transaction() as s:
        return list(s.scalars(select(SignalRecord).order_by(SignalRecord.id)))


def test_a_signal_is_stored_once_and_the_copy_is_a_duplicate(db: Database) -> None:
    signal = factories.signal(ts=FakeClock().now())

    first = store_signal(db, signal, FakeClock())
    again = store_signal(db, signal, FakeClock())

    assert (first.duplicate, again.duplicate) == (False, True)
    assert again.record_id == first.record_id
    assert [r.mode for r in _records(db)] == [Mode.PAPER]
    with db.transaction() as s:  # the phone hears of it once, from the stored copy
        notes = list(s.scalars(select(Notification.body)))
    assert notes == ["PAPER · 📩 Segnale: Acquisto BTC/USDC (trend, 4h) da internal"]


def test_an_integrity_error_that_is_not_a_duplicate_is_not_hidden(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = SignalRecord.from_signal

    def broken(signal: Any, mode: Mode, raw: Any = None) -> SignalRecord:
        record = build(signal, mode, raw)
        record.fingerprint = None  # type: ignore[assignment]  # NOT NULL
        return record

    monkeypatch.setattr(SignalRecord, "from_signal", broken)

    with pytest.raises(IntegrityError):
        store_signal(db, factories.signal(ts=FakeClock().now()), FakeClock())


def test_two_simultaneous_copies_are_stored_once(db: Database) -> None:
    """The second insert arrives while the first is not yet committed."""
    signal = factories.signal(ts=FakeClock().now())
    first_flushed = threading.Event()
    results: dict[str, Any] = {}

    def hold_first(_session: Session, _context: Any) -> None:
        if threading.current_thread().name == "first":
            first_flushed.set()
            time.sleep(0.3)

    def store(name: str) -> None:
        if name == "second":
            first_flushed.wait(5)
        try:
            results[name] = store_signal(db, signal, FakeClock())
        except Exception as exc:  # reported by the assertion below
            results[name] = exc

    event.listen(Session, "after_flush", hold_first)
    try:
        threads = [threading.Thread(target=store, args=(n,), name=n) for n in ("first", "second")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
    finally:
        event.remove(Session, "after_flush", hold_first)

    first, second = results["first"], results["second"]
    assert (first.duplicate, second.duplicate) == (False, True), results
    assert second.record_id == first.record_id
    assert len(_records(db)) == 1
