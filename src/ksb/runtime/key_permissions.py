"""The pre-live check of the Binance API key: what it may do, as Binance states it.

The bot reads the account and trades spot, nothing else. A key that can withdraw,
move funds or trade margin, futures or options is refused, and so is a key usable
from any IP address: if it leaks, it must be worthless anywhere but on this server.

A permission Binance does not mention for the key is a refusal for the four that
matter most (IP restriction, withdrawals, reading, spot trading); any other
permission is refused only when Binance says it is on, including ones added after
this code was written.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from ksb.runtime.errors import StartupRefused

#: Permissions the bot needs: Binance's field and the name of the box on its API page.
REQUIRED = {
    "enableReading": "Enable Reading",
    "enableSpotAndMarginTrading": "Enable Spot & Margin Trading",
}
#: Permissions that may be on and are not needed: FIX is another way to trade spot.
HARMLESS = frozenset({"enableFixApiTrade", "enableFixReadOnly"})
#: Permissions that must be off, with what each lets the key do.
FORBIDDEN = {
    "enableWithdrawals": "prelievi",
    "enableInternalTransfer": "trasferimenti verso i sub-account",
    "permitsUniversalTransfer": "trasferimenti universali tra i conti",
    "enableMargin": "prestiti e trasferimenti del margine",
    "enableFutures": "futures",
    "enableVanillaOptions": "opzioni",
    "enablePortfolioMarginTrading": "portfolio margin",
}
#: These must be stated by Binance: without them the key is not considered safe.
STATED = ("ipRestrict", "enableWithdrawals", *REQUIRED)
PERMISSION_PREFIXES = ("enable", "permits")


class PermissionsSource(Protocol):
    def fetch_key_permissions(self) -> dict[str, Any]: ...


def problems(permissions: Mapping[str, Any]) -> list[str]:
    """What is wrong with the key, in words for the user (empty when it is fine)."""
    found: list[str] = []
    missing = [name for name in STATED if not isinstance(permissions.get(name), bool)]
    if missing:
        found.append("Binance non ha indicato i permessi " + ", ".join(missing))
    granted = [
        FORBIDDEN.get(name, name)
        for name, value in permissions.items()
        if value is True
        and name.startswith(PERMISSION_PREFIXES)
        and name not in REQUIRED
        and name not in HARMLESS
    ]
    if granted:
        found.append(
            "la chiave ha permessi che il bot non deve avere: "
            + ", ".join(granted)
            + ". Su Binance (Gestione API) lascia attivi solo «Enable Reading» e "
            "«Enable Spot & Margin Trading»"
        )
    if permissions.get("ipRestrict") is False:
        found.append(
            "la chiave è usabile da qualsiasi indirizzo IP: su Binance scegli "
            "«Restrict access to trusted IPs only» con l'IP di questo server"
        )
    for name, box in REQUIRED.items():
        if permissions.get(name) is False:
            found.append(f"la chiave non ha il permesso «{box}», che al bot serve")
    return found


def check(source: PermissionsSource) -> None:
    """Refuse a key that may do more (or less) than the bot needs.

    Raises ``ExchangeError`` when Binance cannot be asked: the caller decides.
    """
    found = problems(source.fetch_key_permissions())
    if found:
        raise StartupRefused("chiave API di Binance non sicura per il live: " + "; ".join(found))
