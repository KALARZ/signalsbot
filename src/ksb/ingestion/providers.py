"""External signal providers: one adapter per provider, chosen by name.

A provider is reachable only when ``provider:<name>`` is enabled in the settings
and its secret is set (``KSB_PROVIDER_<NAME>_SECRET``). Every request is signed:
header ``X-KSB-Signature``, the hex HMAC-SHA256 of the raw body keyed with the
secret.

A provider that already sends the v1 format needs no code: the default adapter
validates the body as it is. A provider with its own format gets an adapter
with a single method, ``parse``, registered in ``ADAPTERS``. Either way the
source is set here, so a provider cannot pass itself off as another source.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from ksb.core.signal import Signal

SIGNATURE_HEADER = "X-KSB-Signature"
PREFIX = "provider:"


class ProviderAdapter(Protocol):
    def parse(self, payload: Mapping[str, Any], source: str) -> Signal:
        """Normalize the provider's payload. Raises ``pydantic.ValidationError``."""
        ...


class NativeV1:
    """For providers that send Signal v1 as it is."""

    def parse(self, payload: Mapping[str, Any], source: str) -> Signal:
        return Signal.model_validate({**payload, "source": source})


ADAPTERS: dict[str, ProviderAdapter] = {}
DEFAULT_ADAPTER = NativeV1()


def adapter_for(name: str) -> ProviderAdapter:
    return ADAPTERS.get(name, DEFAULT_ADAPTER)
