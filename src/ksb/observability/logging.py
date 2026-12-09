"""Structured JSON logs with secret redaction.

Two layers of redaction: values of keys that look secret (``api_key``,
``token``...) are replaced, and every known secret value is masked wherever it
appears in a string (an exception message, a URL). Binance request signatures
are masked too.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable, MutableMapping
from typing import Any

import structlog

_SECRET_KEY = re.compile(r"(secret|token|password|passphrase|api[_-]?key|signature)", re.IGNORECASE)
_SIGNATURE = re.compile(r"(signature=)[0-9a-fA-F]+")
MASK = "***"


class Redactor:
    """structlog processor that removes secrets from log events."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def add(self, secret: str) -> None:
        if secret and secret not in self._secrets:
            self._secrets = sorted([*self._secrets, secret], key=len, reverse=True)

    def scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, MASK)
            return _SIGNATURE.sub(r"\1" + MASK, value)
        if isinstance(value, dict):
            return {
                k: MASK if _SECRET_KEY.search(str(k)) else self.scrub(v) for k, v in value.items()
            }
        if isinstance(value, list | tuple):
            return type(value)(self.scrub(v) for v in value)
        return value

    def __call__(
        self, _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        for key in list(event_dict):
            value = event_dict[key]
            if _SECRET_KEY.search(key) and key != "event":
                event_dict[key] = MASK
            elif isinstance(value, BaseException):
                event_dict[key] = self.scrub(f"{type(value).__name__}: {value}")
            else:
                event_dict[key] = self.scrub(value)
        return event_dict


REDACTOR = Redactor()


def configure_logging(*, level: str = "INFO", secrets: Iterable[str] = ()) -> None:
    """Configure structlog (JSON to stdout) and route the standard library logging through it."""
    for secret in secrets:
        REDACTOR.add(secret)
    processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.format_exc_info,
        REDACTOR,
        structlog.processors.JSONRenderer(sort_keys=True, default=str),
    ]
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )
    # Libraries (ccxt, uvicorn, httpx) use the standard library: keep them quiet and redacted.
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_StdlibRedactionFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)


class _StdlibRedactionFilter(logging.Filter):
    """Masks secrets in the message and in the traceback (an exception may carry a URL,
    and Telegram's URLs carry the bot token)."""

    _formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = REDACTOR.scrub(record.getMessage())
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = self._formatter.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = REDACTOR.scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = REDACTOR.scrub(record.stack_info)
        return True


def get_logger(name: str) -> Any:
    return structlog.get_logger(name)
