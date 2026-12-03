"""Webhooks: who may send, what gets stored, and what the sender gets back. Both databases."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

from ksb.api import app as api_module
from ksb.api.app import create_app
from ksb.config.settings import ApiSettings, Secrets, Settings, SourceSettings
from ksb.core.enums import Action, Mode, SignalStatus, Timeframe
from ksb.db.models import SignalRecord
from ksb.db.session import Database, system_state
from ksb.runtime.errors import StartupRefused
from tests.support import factories
from tests.support.clock import FakeClock

TV_IP = "52.89.214.238"
TV_SECRET = "tv-secret-for-tests"
ACME_SECRET = "acme-secret-for-tests"

SOURCES = {
    "internal": SourceSettings(enabled=True, max_age_seconds=300),
    "tradingview": SourceSettings(enabled=True, max_age_seconds=120),
    "provider:acme": SourceSettings(enabled=True, max_age_seconds=120),
}


def _settings(**api: Any) -> Settings:
    return factories.settings(sources=SOURCES, api=ApiSettings(enabled=True, **api))


def _secrets(*, tradingview: str | None = TV_SECRET, acme: str | None = ACME_SECRET) -> Secrets:
    return Secrets(
        database_url=SecretStr("sqlite://"),
        tradingview_webhook_secret=None if tradingview is None else SecretStr(tradingview),
        provider_secrets={} if acme is None else {"acme": SecretStr(acme)},
    )


@dataclass
class Api:
    app: FastAPI
    db: Database
    clock: FakeClock

    def post(
        self,
        path: str,
        body: bytes | dict[str, Any],
        *,
        ip: str = TV_IP,
        headers: dict[str, str] | None = None,
        raise_errors: bool = True,
    ) -> httpx.Response:
        content = body if isinstance(body, bytes) else json.dumps(body).encode()

        async def call() -> httpx.Response:
            transport = httpx.ASGITransport(
                app=self.app, client=(ip, 40000), raise_app_exceptions=raise_errors
            )
            async with httpx.AsyncClient(transport=transport, base_url="http://ksb.test") as c:
                return await c.post(
                    path,
                    content=content,
                    headers={"content-type": "application/json", **(headers or {})},
                )

        return asyncio.run(call())

    def records(self) -> list[SignalRecord]:
        with self.db.transaction() as s:
            return list(s.query(SignalRecord).order_by(SignalRecord.id))


def _api(engine: Engine, settings: Settings | None = None) -> Api:
    db = Database(engine)
    db.create_schema()
    clock = FakeClock()
    app = create_app(db=db, settings=settings or _settings(), secrets=_secrets(), clock=clock)
    return Api(app, db, clock)


@pytest.fixture
def api(engine: Engine) -> Api:
    return _api(engine)


def _alert(**overrides: Any) -> dict[str, Any]:
    alert: dict[str, Any] = {
        "secret": TV_SECRET,
        "signal_id": "BTCUSDC-240-1764748800000-buy",
        "strategy": "trend",
        "symbol": "BINANCE:BTCUSDC",
        "action": "buy",
        "price": "90000.10",
        "stop_loss": "88200",
        "timeframe": "240",
        "timestamp": "2026-12-03T08:00:05Z",
    }
    alert.update(overrides)
    return alert


def _signed(body: bytes, secret: str = ACME_SECRET) -> dict[str, str]:
    return {"X-KSB-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


# ---------------------------------------------------------------------- TradingView


def test_an_alert_is_converted_and_saved_without_its_secret(api: Api) -> None:
    # Pine writes {{close}} as a JSON number: it must be read as an exact decimal, since
    # a float keeps only ~17 digits. Whatever source the body claims, it is TradingView.
    alert = _alert(price=None, stop_loss=None, source="internal")
    raw = (
        json.dumps(alert)
        .replace('"price": null', '"price": 90000.123456789012345678')
        .replace('"stop_loss": null', '"stop_loss": 88200.15')
    )

    response = api.post("/webhooks/tradingview", raw.encode())

    assert (response.status_code, response.json()) == (200, {"status": "accepted"})
    [record] = api.records()
    assert (record.source, record.symbol, record.timeframe) == (
        "tradingview",
        "BTC/USDC",
        Timeframe("4h"),
    )
    assert (record.price, record.stop_loss) == (
        Decimal("90000.123456789012345678"),
        Decimal("88200.15"),
    )
    assert (record.status, record.mode, record.received_at) == (
        SignalStatus.RECEIVED,
        Mode.PAPER,
        api.clock.now(),
    )
    assert record.raw_payload is not None and "secret" not in record.raw_payload
    assert TV_SECRET not in json.dumps(record.raw_payload)


def test_a_pine_sell_is_a_close_never_a_short(api: Api) -> None:
    response = api.post("/webhooks/tradingview", _alert(action="sell", take_profit="95000"))

    assert response.status_code == 200
    [record] = api.records()
    assert (record.action, record.stop_loss, record.take_profit) == (Action.CLOSE, None, None)


def test_the_same_alert_twice_is_saved_once_and_answered_200(api: Api) -> None:
    first = api.post("/webhooks/tradingview", _alert())
    again = api.post("/webhooks/tradingview", _alert())

    assert first.json() == {"status": "accepted"}
    assert (again.status_code, again.json()) == (200, {"status": "duplicate"})
    assert len(api.records()) == 1


def test_signals_are_saved_in_the_mode_in_force(api: Api) -> None:
    with api.db.transaction() as s:
        system_state(s).mode = Mode.TESTNET

    api.post("/webhooks/tradingview", _alert())

    assert [r.mode for r in api.records()] == [Mode.TESTNET]


@pytest.mark.parametrize("secret", ["wrong", "", None, 12345])
def test_a_wrong_or_missing_secret_is_refused(api: Api, secret: object) -> None:
    alert = _alert(secret=secret)
    if secret is None:
        del alert["secret"]

    response = api.post("/webhooks/tradingview", alert)

    assert (response.status_code, response.json()) == (401, {"error": "unauthorized"})
    assert api.records() == []


def test_an_address_outside_the_tradingview_list_is_refused(api: Api) -> None:
    response = api.post("/webhooks/tradingview", _alert(), ip="203.0.113.9")

    assert response.status_code == 403
    assert api.records() == []


def test_invalid_signals_get_the_reason_but_not_the_values(api: Api) -> None:
    response = api.post("/webhooks/tradingview", _alert(stop_loss="95000"))

    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid signal"
    assert "stop_loss must be below price" in body["fields"][0]["reason"]
    assert "95000" not in response.text and TV_SECRET not in response.text
    assert api.records() == []


def test_unknown_fields_are_refused(api: Api) -> None:
    alert = _alert()
    alert["stoploss"] = alert.pop("stop_loss")  # a typo must not pass as a signal without stop

    response = api.post("/webhooks/tradingview", alert)

    assert response.status_code == 422
    assert {f["field"] for f in response.json()["fields"]} >= {"stoploss"}


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b"{" * 5000 + b"}" * 5000])
def test_bodies_that_are_not_a_json_object_are_refused(api: Api, body: bytes) -> None:
    assert api.post("/webhooks/tradingview", body).status_code == 400


def test_bodies_over_16_kb_are_refused(api: Api) -> None:
    big = _alert(signal_id="x", padding="y" * 17_000)

    assert api.post("/webhooks/tradingview", big).status_code == 413
    assert api.records() == []


def test_a_declared_size_over_the_limit_is_refused_before_reading(api: Api) -> None:
    response = api.post("/webhooks/tradingview", _alert(), headers={"content-length": "20000"})

    assert response.status_code == 413


def test_a_streamed_body_over_the_limit_is_cut_off(api: Api) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(20):
            yield b" " * 1024

    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=api.app, client=(TV_IP, 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://ksb.test") as c:
            return await c.post("/webhooks/tradingview", content=chunks())

    assert asyncio.run(call()).status_code == 413


def test_too_many_requests_from_one_address_are_refused(engine: Engine) -> None:
    api = _api(engine, _settings(rate_limit_per_minute_ip=3))

    codes = [
        api.post("/webhooks/tradingview", _alert(signal_id=f"s{i}")).status_code for i in range(4)
    ]

    assert codes == [200, 200, 200, 429]


def test_too_many_signals_from_one_source_are_refused(engine: Engine) -> None:
    api = _api(engine, _settings(rate_limit_per_minute_source=2))

    codes = [
        api.post("/webhooks/tradingview", _alert(signal_id=f"s{i}")).status_code for i in range(3)
    ]

    assert codes == [200, 200, 429]
    assert len(api.records()) == 2


def test_tradingview_answers_404_unless_enabled(engine: Engine) -> None:
    api = _api(engine, factories.settings(api=ApiSettings(enabled=True)))

    assert api.post("/webhooks/tradingview", _alert()).status_code == 404


def test_tradingview_enabled_without_a_secret_does_not_start(engine: Engine) -> None:
    with pytest.raises(StartupRefused, match="KSB_TRADINGVIEW_WEBHOOK_SECRET"):
        create_app(
            db=Database(engine),
            settings=_settings(),
            secrets=_secrets(tradingview=None),
            clock=FakeClock(),
        )


# ---------------------------------------------------------------------- providers


def _provider_signal(**overrides: Any) -> bytes:
    signal = {
        "signal_id": "acme-778",
        "source": "internal",  # whatever it claims, it is provider:acme
        "strategy": "trend",
        "symbol": "BTC/USDC",
        "action": "buy",
        "price": "90000",
        "stop_loss": "88200",
        "timeframe": "4h",
        "timestamp": "2026-12-03T08:00:00Z",
    }
    signal.update(overrides)
    return json.dumps(signal).encode()


def test_a_signed_provider_signal_is_saved_under_the_provider(api: Api) -> None:
    body = _provider_signal()

    response = api.post("/webhooks/providers/acme", body, ip="198.51.100.7", headers=_signed(body))

    assert response.json() == {"status": "accepted"}
    assert [r.source for r in api.records()] == ["provider:acme"]


@pytest.mark.parametrize("headers", [{}, {"X-KSB-Signature": "00" * 32}])
def test_an_unsigned_or_badly_signed_request_is_refused(api: Api, headers: dict[str, str]) -> None:
    response = api.post("/webhooks/providers/acme", _provider_signal(), headers=headers)

    assert response.status_code == 401
    assert api.records() == []


def test_an_unsigned_sender_learns_nothing_about_the_payload(api: Api) -> None:
    assert api.post("/webhooks/providers/acme", b"not json").status_code == 401


def test_the_provider_route_has_its_own_address_budget(engine: Engine) -> None:
    api = _api(engine, _settings(rate_limit_per_minute_ip=2))
    codes = []
    for i in range(3):
        body = _provider_signal(signal_id=f"acme-{i}")
        codes.append(api.post("/webhooks/providers/acme", body, headers=_signed(body)).status_code)

    assert codes == [200, 200, 429]
    assert api.post("/webhooks/tradingview", _alert()).status_code == 200


def test_a_signature_made_with_another_body_is_refused(api: Api) -> None:
    headers = _signed(_provider_signal(price="1"))

    response = api.post("/webhooks/providers/acme", _provider_signal(), headers=headers)

    assert response.status_code == 401


def test_an_unknown_or_disabled_provider_is_not_found(api: Api) -> None:
    body = _provider_signal()

    assert api.post("/webhooks/providers/other", body, headers=_signed(body)).status_code == 404


def test_an_enabled_provider_without_a_secret_does_not_start(engine: Engine) -> None:
    with pytest.raises(StartupRefused, match="acme"):
        create_app(
            db=Database(engine),
            settings=_settings(),
            secrets=_secrets(acme=None),
            clock=FakeClock(),
        )


# ---------------------------------------------------------------------- failures


def test_a_database_that_does_not_answer_gets_503(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_args: Any, **_kwargs: Any) -> None:
        raise OperationalError("INSERT", None, Exception("connection refused"))

    monkeypatch.setattr(api_module, "store_signal", down)

    assert api.post("/webhooks/tradingview", _alert()).status_code == 503


def test_unexpected_errors_carry_no_details(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("table signals at 10.0.0.5 with password hunter2")

    monkeypatch.setattr(api_module, "store_signal", broken)

    response = api.post("/webhooks/tradingview", _alert(), raise_errors=False)

    assert (response.status_code, response.json()) == (500, {"error": "internal error"})


def test_health_answers_without_details(api: Api) -> None:
    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ksb.test") as c:
            return await c.get("/health")

    response = asyncio.run(call())

    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    assert api.post("/docs", b"{}").status_code in (404, 405)
