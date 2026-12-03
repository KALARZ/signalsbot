"""Webhooks for TradingView and external providers. Off by default.

It is the only process reachable from the Internet, so it does as little as
possible: check the sender, check the payload, save the signal and answer at
once. The engine picks the signal up from the database.

Order of the checks: the source is enabled, the sender's IP is allowed
(TradingView), the per-IP rate, the body size (16 KB), the secret or the
signature, the per-source rate, the schema. Errors never carry internal
details; a duplicate gets 200, so the sender does not retry.
"""

from __future__ import annotations

import json
from decimal import Decimal
from ipaddress import ip_address, ip_network
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from ksb.api.ratelimit import RateLimiter
from ksb.config.settings import Secrets, Settings
from ksb.core.signal import Signal
from ksb.core.timeutil import Clock
from ksb.db.session import DATABASE_DOWN, Database
from ksb.ingestion import tradingview
from ksb.ingestion.auth import Unauthorized, signature_matches
from ksb.ingestion.providers import PREFIX, SIGNATURE_HEADER, adapter_for
from ksb.ingestion.store import store_signal
from ksb.observability.logging import get_logger
from ksb.runtime.errors import StartupRefused

MAX_FIELD_ERRORS = 10

log = get_logger("api")


def create_app(*, db: Database, settings: Settings, secrets: Secrets, clock: Clock) -> FastAPI:
    cfg = settings.api
    tv = settings.sources.get(tradingview.SOURCE)
    tv_enabled = tv is not None and tv.enabled
    tv_secret = secrets.tradingview_webhook_secret
    if tv_enabled and tv_secret is None:
        raise StartupRefused(
            "TradingView è attivo ma KSB_TRADINGVIEW_WEBHOOK_SECRET non è impostato"
        )
    providers = {
        name[len(PREFIX) :]
        for name, source in settings.sources.items()
        if name.startswith(PREFIX) and source.enabled
    }
    unsigned = sorted(providers - set(secrets.provider_secrets))
    if unsigned:
        raise StartupRefused("provider attivi senza secret: " + ", ".join(unsigned))
    allowlist = [ip_network(item, strict=False) for item in cfg.tradingview_ip_allowlist]
    # One per-IP budget per route: a flood on the provider route cannot use up TradingView's.
    tv_per_ip = RateLimiter(cfg.rate_limit_per_minute_ip)
    provider_per_ip = RateLimiter(cfg.rate_limit_per_minute_ip)
    per_source = RateLimiter(cfg.rate_limit_per_minute_source)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(Exception)
    async def _unexpected(_request: Request, exc: Exception) -> JSONResponse:
        log.error("api_error", error=type(exc).__name__)
        return _error(500, "internal error")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/tradingview")
    async def from_tradingview(request: Request) -> JSONResponse:
        if not tv_enabled or tv_secret is None:
            return _error(404, "not found")
        ip = _client_ip(request)
        if cfg.enforce_tradingview_ip_allowlist and not _allowed(ip, allowlist):
            log.warning("webhook_ip_refused", source=tradingview.SOURCE, ip=ip)
            return _error(403, "forbidden")
        if not tv_per_ip.allow(ip):
            return _error(429, "too many requests")
        body = await _read_body(request, cfg.max_body_bytes)
        if body is None:
            return _error(413, "payload too large")
        payload = _json_object(body)
        if payload is None:
            return _error(400, "invalid json")
        try:
            signal, stored = tradingview.parse(
                payload, secret=tv_secret, quote_asset=settings.quote_asset
            )
        except Unauthorized:
            log.warning("webhook_unauthorized", source=tradingview.SOURCE, ip=ip)
            return _error(401, "unauthorized")
        except ValidationError as exc:
            return _invalid(tradingview.SOURCE, ip, exc)
        if not per_source.allow(tradingview.SOURCE):
            return _error(429, "too many requests")
        return await _save(signal, stored, ip)

    @app.post("/webhooks/providers/{name}")
    async def from_provider(name: str, request: Request) -> JSONResponse:
        if name not in providers:
            return _error(404, "not found")
        source = PREFIX + name
        ip = _client_ip(request)
        if not provider_per_ip.allow(ip):
            return _error(429, "too many requests")
        body = await _read_body(request, cfg.max_body_bytes)
        if body is None:
            return _error(413, "payload too large")
        secret = secrets.provider_secrets[name]
        if not signature_matches(body, request.headers.get(SIGNATURE_HEADER), secret):
            log.warning("webhook_unauthorized", source=source, ip=ip)
            return _error(401, "unauthorized")
        if not per_source.allow(source):
            return _error(429, "too many requests")
        payload = _json_object(body)
        if payload is None:
            return _error(400, "invalid json")
        try:
            signal = adapter_for(name).parse(payload, source)
        except ValidationError as exc:
            return _invalid(source, ip, exc)
        return await _save(signal, payload, ip)

    async def _save(signal: Signal, raw: dict[str, Any], ip: str) -> JSONResponse:
        try:
            stored = await run_in_threadpool(store_signal, db, signal, clock, raw_payload=raw)
        except DATABASE_DOWN:
            log.error("signal_not_saved", source=signal.source, signal_id=signal.signal_id)
            return _error(503, "unavailable")
        status = "duplicate" if stored.duplicate else "accepted"
        log.info(
            "signal_received",
            source=signal.source,
            signal_id=signal.signal_id,
            record=stored.record_id,
            status=status,
            ip=ip,
        )
        return JSONResponse({"status": status})

    return app


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _invalid(source: str, ip: str, exc: ValidationError) -> JSONResponse:
    # Field and reason only: the input values are not echoed back.
    fields = [
        {"field": ".".join(str(part) for part in error["loc"]), "reason": error["msg"]}
        for error in exc.errors()[:MAX_FIELD_ERRORS]
    ]
    log.info("signal_invalid", source=source, ip=ip, fields=fields)
    return JSONResponse({"error": "invalid signal", "fields": fields}, status_code=422)


def _client_ip(request: Request) -> str:
    # Behind the reverse proxy, uvicorn's proxy headers put the real client here.
    return request.client.host if request.client is not None else "unknown"


def _allowed(ip: str, allowlist: list[Any]) -> bool:
    try:
        address = ip_address(ip)
    except ValueError:
        return False
    return any(address in network for network in allowlist)


async def _read_body(request: Request, limit: int) -> bytes | None:
    """The body, or None if it is larger than ``limit`` (read no further than that)."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _json_object(body: bytes) -> dict[str, Any] | None:
    """Decimals are read as ``Decimal``, so prices keep every digit they were sent with."""
    try:
        value = json.loads(body, parse_float=Decimal)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None
