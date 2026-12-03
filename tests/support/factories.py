"""Builders for test objects: symbol rules, settings, signals."""

from __future__ import annotations

import itertools
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from ksb.config.settings import Settings, StrategySettings
from ksb.core.signal import Signal
from ksb.execution.adapters.base import SymbolRules

D = Decimal
BTC = "BTC/USDC"
ETH = "ETH/USDC"
ALL_ORDER_TYPES = frozenset(
    {"LIMIT", "LIMIT_MAKER", "MARKET", "STOP_LOSS", "STOP_LOSS_LIMIT", "TAKE_PROFIT"}
)
_ids = itertools.count(1)


def rules(symbol: str = BTC, **overrides: Any) -> SymbolRules:
    """Rules shaped like Binance BTC/USDC."""
    base, quote = symbol.split("/")
    values: dict[str, Any] = {
        "symbol": symbol,
        "base": base,
        "quote": quote,
        "trading": True,
        "tick_size": D("0.01"),
        "step_size": D("0.00001"),
        "min_qty": D("0.00001"),
        "max_qty": D("9000"),
        "market_step_size": D("0.00001"),
        "market_min_qty": D("0.00001"),
        "market_max_qty": D("100"),
        "min_notional": D("5"),
        "apply_min_notional_to_market": True,
        "order_types": ALL_ORDER_TYPES,
        "oco_allowed": True,
    }
    values.update(overrides)
    return SymbolRules(**values)


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "symbols": [BTC, ETH],
        "strategies": {"trend": StrategySettings(enabled=True)},
    }
    values.update(overrides)
    return Settings.model_validate(values)


def signal(
    *,
    ts: datetime,
    symbol: str = BTC,
    strategy: str = "trend",
    action: str = "buy",
    price: str | None = "90000",
    stop_loss: str | None = "88200",
    take_profit: str | None = None,
    trailing_stop_pct: str | None = None,
    source: str = "internal",
    timeframe: str = "4h",
    order_type: str = "market",
    signal_id: str | None = None,
    expires_in: timedelta | None = None,
) -> Signal:
    data: dict[str, Any] = {
        "signal_id": signal_id or f"test-{next(_ids)}",
        "source": source,
        "strategy": strategy,
        "symbol": symbol,
        "action": action,
        "order_type": order_type,
        "timeframe": timeframe,
        "timestamp": ts,
    }
    if action != "close":
        data.update(price=price, stop_loss=stop_loss, take_profit=take_profit)
        if trailing_stop_pct is not None:
            data["trailing_stop_pct"] = trailing_stop_pct
    if expires_in is not None:
        data["expires_at"] = ts + expires_in
    return Signal.model_validate(data)
