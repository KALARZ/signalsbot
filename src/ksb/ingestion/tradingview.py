"""TradingView alerts to Signal v1.

TradingView cannot send custom headers, so the secret travels in the JSON body:
it is checked in constant time and removed before anything is stored. Tickers
and intervals arrive with TradingView's names and are converted here; the
source is always set to ``tradingview``, whatever the body says.

Pine strategies often send "sell" to leave a long: on a long-only bot that is a
``close``, never a short.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import SecretStr

from ksb.core.signal import Signal
from ksb.ingestion.auth import Unauthorized, secret_matches

SOURCE = "tradingview"
# TradingView's {{interval}} values; values already in our format pass unchanged.
TIMEFRAMES = {
    "1": "1m",
    "5": "5m",
    "15": "15m",
    "30": "30m",
    "60": "1h",
    "120": "2h",
    "240": "4h",
    "360": "6h",
    "720": "12h",
    "D": "1d",
    "1D": "1d",
    "W": "1w",
    "1W": "1w",
}
ENTRY_ONLY = ("stop_loss", "take_profit", "trailing_stop_pct", "order_type")


def parse(
    payload: Mapping[str, Any], *, secret: SecretStr, quote_asset: str
) -> tuple[Signal, dict[str, Any]]:
    """The signal, and the payload to store (without the secret).

    Raises ``Unauthorized`` for a wrong secret, ``pydantic.ValidationError`` for
    a payload that is not a valid signal.
    """
    if not secret_matches(payload.get("secret"), secret):
        raise Unauthorized
    stored = {key: value for key, value in payload.items() if key != "secret"}
    body = dict(stored)
    body["source"] = SOURCE
    if "symbol" in body:
        body["symbol"] = _symbol(body["symbol"], quote_asset)
    if "timeframe" in body:
        body["timeframe"] = TIMEFRAMES.get(str(body["timeframe"]).strip(), body["timeframe"])
    if body.get("action") == "sell":
        body["action"] = "close"
        for key in ENTRY_ONLY:
            body.pop(key, None)
    return Signal.model_validate(body), stored


def _symbol(value: object, quote_asset: str) -> object:
    """``BTCUSDC`` or ``BINANCE:BTCUSDC`` to ``BTC/USDC``; anything else is left to the model."""
    if not isinstance(value, str):
        return value
    ticker = value.split(":")[-1].strip().upper()
    if "/" not in ticker and ticker.endswith(quote_asset) and len(ticker) > len(quote_asset):
        return f"{ticker[: -len(quote_asset)]}/{quote_asset}"
    return ticker
