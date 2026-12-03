"""Authentication of webhook senders. Every comparison takes constant time."""

from __future__ import annotations

import hashlib
import hmac

from pydantic import SecretStr


class Unauthorized(Exception):
    """Missing or wrong secret or signature."""


def secret_matches(supplied: object, expected: SecretStr) -> bool:
    if not isinstance(supplied, str) or not supplied:
        return False
    return hmac.compare_digest(supplied.encode(), expected.get_secret_value().encode())


def signature_matches(body: bytes, signature: str | None, secret: SecretStr) -> bool:
    """``signature``: hex HMAC-SHA256 of the raw body, keyed with the provider's secret."""
    if not signature:
        return False
    expected = hmac.new(secret.get_secret_value().encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.strip().lower().encode())
