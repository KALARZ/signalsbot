"""Backtest of the bot's portfolio: its strategies, its risk rules, realistic costs.

The simulation follows what the live bot does, step by step, on hourly bars:

- a signal is read when its bar closes; its order executes at the open of the
  next hourly bar (live: a few seconds after the close), at the ask plus
  slippage. Entries are LIMIT IOC orders up to ``max_entry_slippage_pct`` above
  the ask, so they fill; exits sell at the bid minus slippage;
- before an entry, the Validator's checks (stop distance, price drift) and the
  Risk Manager's (positions, risk budgets, exposure, cash, size from the stop
  with ``risk/sizing.py``) are applied with the same formulas as live;
- the stop rests on the exchange: it executes when a bar trades at or below it,
  at the stop (or at the open, if the bar opens below it) minus the stop
  slippage; a take profit executes at its price when a bar trades above it.
  When both are reached in the same bar the stop is assumed first;
- a trailing stop is raised at each close behind the highest price seen, and
  takes effect from the next bar (live it moves within the bar: this is the
  cautious side);
- fees are charged on every execution (on buys in the base asset, as on
  Binance); positions are valued at the bid net of the selling fee;
- the loss limits (``brakes``) work as in the guardian: 24 hours and 7 days
  block entries for 24 hours and 7 days, and their budgets shrink the sizes as
  the Risk Manager does. The drawdown lock waits for a manual reset, simulated
  as a pause of ``drawdown_pause_days`` that restarts the peak. Flat and with
  less room above the drawdown floor than half a trade, the bot locks as at the
  floor (``ksb.portfolio.equity``): simulated the same way, counted apart as
  "stuck". Without ``brakes`` (the analysis of one strategy alone) only the
  limits of risk per trade, open risk, positions, exposure and cash apply.

Prices, quantities and cash are floats here; the size is computed by the same
decimal function the Risk Manager uses.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd

from ksb.config.settings import RiskLimits, Settings
from ksb.core.enums import Timeframe
from ksb.execution.adapters.base import SymbolRules
from ksb.risk.sizing import SizeRequest, size_position

HUNDRED = 100.0
DAY_SECONDS = 86_400
WEEK_SECONDS = 7 * DAY_SECONDS
DRAWDOWN_PAUSE_DAYS = 7
#: No position and less room above the drawdown floor than this share of the risk
#: per trade: the bot locks as at the floor. The same as ``ksb.portfolio.equity.
#: STUCK_SHARE`` (a test checks it), not imported: research needs no database layer.
STUCK_SHARE = 0.5
#: Exchange rules for research: a fine grid, so that sizes are not distorted by old prices.
RESEARCH_STEP = Decimal("1e-8")
MIN_NOTIONAL = Decimal(5)


@dataclass(frozen=True, slots=True)
class Costs:
    """Fractions: 0.001 = 0.1%."""

    fee: float
    half_spread: float
    slippage: float
    stop_slippage: float

    @classmethod
    def from_settings(cls, settings: Settings) -> Costs:
        costs = settings.research.costs
        return cls(
            fee=float(settings.sizing.fee_rate_pct) / HUNDRED,
            half_spread=float(costs.spread_pct) / HUNDRED / 2,
            slippage=float(costs.slippage_pct) / HUNDRED,
            stop_slippage=float(costs.stop_slippage_pct) / HUNDRED,
        )


@dataclass(frozen=True, slots=True)
class Rules:
    """The Validator's and the Risk Manager's limits, as fractions of equity or of price."""

    risk_per_trade: float
    max_open_risk: float
    max_positions: int
    max_notional: float
    max_asset_exposure: float
    daily_loss: float
    weekly_loss: float
    max_drawdown: float
    max_entry_slippage: float
    cash_reserve: float
    sizing_fee: Decimal
    sizing_stop_slippage: Decimal  # assumed by the sizing and by the open risk
    min_stop_distance: float
    max_stop_distance: float
    max_price_drift: float
    trail_min_move: float
    drawdown_pause_days: int = DRAWDOWN_PAUSE_DAYS

    @classmethod
    def from_settings(cls, settings: Settings, limits: RiskLimits | None = None) -> Rules:
        limits = limits or settings.risk_limits
        sizing = settings.sizing
        # Binance spot allows stop-market orders on the basket's pairs: no stop-limit buffer.
        return cls(
            risk_per_trade=float(limits.risk_per_trade_pct) / HUNDRED,
            max_open_risk=float(limits.max_open_risk_pct) / HUNDRED,
            max_positions=limits.max_open_positions,
            max_notional=float(limits.max_notional_pct) / HUNDRED,
            max_asset_exposure=float(limits.max_asset_exposure_pct) / HUNDRED,
            daily_loss=float(limits.daily_loss_limit_pct) / HUNDRED,
            weekly_loss=float(limits.weekly_loss_limit_pct) / HUNDRED,
            max_drawdown=float(limits.max_drawdown_pct) / HUNDRED,
            max_entry_slippage=float(limits.max_entry_slippage_pct) / HUNDRED,
            cash_reserve=float(sizing.cash_reserve_pct) / HUNDRED,
            sizing_fee=sizing.fee_rate_pct / 100,
            sizing_stop_slippage=sizing.stop_slippage_pct / 100,
            min_stop_distance=float(sizing.min_stop_distance_pct) / HUNDRED,
            max_stop_distance=float(sizing.max_stop_distance_pct) / HUNDRED,
            max_price_drift=float(sizing.max_price_drift_fraction),
            trail_min_move=float(settings.execution.trail_min_move_pct) / HUNDRED,
        )


@dataclass(slots=True)
class Stream:
    """The signals of one strategy on one symbol (``ksb.strategies.base.SIGNAL_COLUMNS``)."""

    strategy: str
    symbol: str
    timeframe: Timeframe
    signals: pd.DataFrame
    max_bars: int | None = None


@dataclass(slots=True)
class ExecutionPath:
    """Hourly bars of every symbol on one time grid (NaN where a symbol has no bar)."""

    index: pd.DatetimeIndex
    timeframe: Timeframe
    open: dict[str, list[float]]
    high: dict[str, list[float]]
    low: dict[str, list[float]]
    close: dict[str, list[float]]

    @classmethod
    def build(
        cls,
        bars: Mapping[str, pd.DataFrame],
        timeframe: Timeframe,
        *,
        start: datetime | pd.Timestamp | None = None,
        end: datetime | pd.Timestamp | None = None,
    ) -> ExecutionPath:
        index = pd.DatetimeIndex(sorted(set().union(*(f.index for f in bars.values()))))
        if start is not None:
            index = index[index >= pd.Timestamp(start)]
        if end is not None:
            index = index[index < pd.Timestamp(end)]
        columns: dict[str, dict[str, list[float]]] = {
            k: {} for k in ("open", "high", "low", "close")
        }
        for symbol, frame in bars.items():
            aligned = frame.reindex(index)
            for key in columns:
                columns[key][symbol] = aligned[key].to_numpy(dtype="float64").tolist()
        return cls(
            index, timeframe, columns["open"], columns["high"], columns["low"], columns["close"]
        )


@dataclass(slots=True)
class Trade:
    strategy: str
    symbol: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    entry_price: float
    exit_price: float
    quantity: float
    cost: float  # quote paid, fee included
    proceeds: float  # quote received, fee deducted
    risk: float  # quote at risk when opened (sizing's unit loss times quantity)
    reason: str  # signal | stop | take_profit | time | end | unprotectable

    @property
    def pnl(self) -> float:
        return self.proceeds - self.cost


@dataclass(slots=True)
class _Position:
    stream: int
    symbol: str
    base: str
    quantity: float  # held, net of the buying fee
    entry_price: float
    entry_index: int
    entry_time: pd.Timestamp
    cost: float
    risk: float
    stop: float
    take_profit: float | None
    trailing_pct: float | None
    trail_high: float | None = None


@dataclass(slots=True)
class _Entry:
    stream: int
    price: float
    stop: float
    take_profit: float | None
    trailing_pct: float | None


@dataclass(slots=True)
class BacktestResult:
    equity: pd.Series  # at every bar close of the execution path
    exposure: pd.Series  # value of the positions / equity
    trades: list[Trade]
    initial: float
    rejected: dict[str, int] = field(default_factory=dict)
    halts: dict[str, int] = field(default_factory=dict)
    fees: float = 0.0

    def trades_frame(self) -> pd.DataFrame:
        rows = [
            {
                "strategy": t.strategy,
                "symbol": t.symbol,
                "entry_time": t.entry_time,
                "exit_time": t.exit_time,
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "quantity": t.quantity,
                "cost": t.cost,
                "pnl": t.pnl,
                "return": t.pnl / t.cost if t.cost else 0.0,
                "r": t.pnl / t.risk if t.risk > 0 else float("nan"),
                "reason": t.reason,
            }
            for t in self.trades
        ]
        return pd.DataFrame(rows)


def _research_rules(symbol: str) -> SymbolRules:
    base, quote = symbol.split("/")
    return SymbolRules(
        symbol=symbol,
        base=base,
        quote=quote,
        trading=True,
        tick_size=RESEARCH_STEP,
        step_size=RESEARCH_STEP,
        min_qty=RESEARCH_STEP,
        max_qty=Decimal(10) ** 15,
        market_step_size=RESEARCH_STEP,
        market_min_qty=RESEARCH_STEP,
        market_max_qty=Decimal(10) ** 15,
        min_notional=MIN_NOTIONAL,
        apply_min_notional_to_market=True,
        order_types=frozenset({"LIMIT", "MARKET", "STOP_LOSS", "STOP_LOSS_LIMIT", "LIMIT_MAKER"}),
        oco_allowed=True,
    )


def _dec(value: float) -> Decimal:
    return Decimal(repr(value))


def _signal_events(
    streams: Sequence[Stream], path: ExecutionPath
) -> dict[int, list[tuple[int, tuple[Any, ...]]]]:
    """Rows with an entry or an exit, by the execution bar at whose close they are read."""
    step = pd.Timedelta(seconds=path.timeframe.seconds)
    closes = path.index + step
    events: dict[int, list[tuple[int, tuple[Any, ...]]]] = {}
    for number, stream in enumerate(streams):
        rows = stream.signals[stream.signals["entry"] | stream.signals["exit"]]
        if rows.empty:
            continue
        bar_closes = rows.index + pd.Timedelta(seconds=stream.timeframe.seconds)
        # The first execution bar closing at or after the signal's bar.
        positions = closes.searchsorted(bar_closes, side="left")
        values = rows[["price", "entry", "exit", "stop", "take_profit", "trailing_pct"]]
        for position, row in zip(positions, values.itertuples(index=False), strict=True):
            if position < len(closes):
                events.setdefault(int(position), []).append((number, tuple(row)))
    return events


def run_backtest(
    streams: Sequence[Stream],
    path: ExecutionPath,
    *,
    rules: Rules,
    costs: Costs,
    initial: float,
    brakes: bool = True,
) -> BacktestResult:
    """Simulate the streams together, sharing one account and the bot's risk limits."""
    n = len(path.index)
    times = path.index
    bars_per_day = max(1, DAY_SECONDS // path.timeframe.seconds)
    bars_per_week = max(1, WEEK_SECONDS // path.timeframe.seconds)
    pause_bars = rules.drawdown_pause_days * bars_per_day
    events = _signal_events(streams, path)
    symbol_rules = {s.symbol: _research_rules(s.symbol) for s in streams}
    bases = {s.symbol: s.symbol.split("/")[0] for s in streams}
    max_seconds = [
        None if s.max_bars is None else s.max_bars * s.timeframe.seconds for s in streams
    ]
    hs, fee, slip, stop_slip = costs.half_spread, costs.fee, costs.slippage, costs.stop_slippage
    sizing_fee = float(rules.sizing_fee)
    sizing_stop = float(rules.sizing_stop_slippage)
    tp_buffer = 1 + hs

    cash = initial
    positions: dict[int, _Position] = {}  # by stream: one position per strategy and symbol
    trades: list[Trade] = []
    rejected: dict[str, int] = {}
    halts = {"daily": 0, "weekly": 0, "drawdown": 0, "stuck": 0}
    fees = 0.0
    last_close: dict[str, float] = {}
    equity = np.empty(n)
    exposure = np.empty(n)
    halted_until = -1  # entries blocked while i < halted_until
    halt_reason = ""
    locked_until = -1
    peak = initial
    pending_exits: dict[int, str] = {}  # stream -> reason
    pending_entries: list[_Entry] = []

    def reject(reason: str) -> None:
        rejected[reason] = rejected.get(reason, 0) + 1

    def mark(price_of: dict[str, float]) -> tuple[float, float, dict[str, float]]:
        """Equity, open risk and exposure by base asset, as the Risk Manager values them."""
        value_total = 0.0
        risk_total = 0.0
        by_base: dict[str, float] = {}
        for position in positions.values():
            price = price_of.get(position.symbol, position.entry_price)
            value = position.quantity * price * (1 - hs) * (1 - sizing_fee)
            at_stop = position.quantity * position.stop * (1 - sizing_stop) * (1 - sizing_fee)
            value_total += value
            risk_total += max(0.0, value - at_stop)
            by_base[position.base] = by_base.get(position.base, 0.0) + value
        return cash + value_total, risk_total, by_base

    def close_position(stream: int, i: int, price: float, reason: str) -> None:
        nonlocal cash, fees
        position = positions.pop(stream)
        gross = position.quantity * price
        paid = gross * fee
        cash += gross - paid
        fees += paid
        trades.append(
            Trade(
                strategy=streams[stream].strategy,
                symbol=position.symbol,
                entry_time=position.entry_time,
                exit_time=times[i],
                entry_price=position.entry_price,
                exit_price=price,
                quantity=position.quantity,
                cost=position.cost,
                proceeds=gross - paid,
                risk=position.risk,
                reason=reason,
            )
        )

    def reference(i: int, span: int) -> float:
        return float(equity[i - span]) if i - span >= 0 else initial

    for i in range(n):
        # ---------------------------------------------------------------- orders at the open
        if pending_exits:
            for stream, reason in pending_exits.items():
                position = positions.get(stream)
                if position is None:
                    continue
                price = path.open[position.symbol][i]
                if math.isnan(price):
                    continue  # no market this hour: try again at the next open
                close_position(stream, i, price * (1 - hs) * (1 - slip), reason)
            pending_exits = {k: v for k, v in pending_exits.items() if k in positions}
        if pending_entries:
            entries, pending_entries = pending_entries, []
            opens = {s: path.open[s][i] for s in {streams[e.stream].symbol for e in entries}}
            for entry in entries:
                source = streams[entry.stream]
                ask_open = opens[source.symbol]
                if math.isnan(ask_open):
                    reject("no_price")
                    continue
                if i < halted_until or i < locked_until:
                    reject("halted")
                    continue
                if entry.stream in positions:
                    reject("open_position")
                    continue
                if len(positions) >= rules.max_positions:
                    reject("max_positions")
                    continue
                distance = entry.price - entry.stop
                if not (
                    rules.min_stop_distance <= distance / entry.price <= rules.max_stop_distance
                ):
                    reject("stop_distance")
                    continue
                ask = ask_open * (1 + hs)
                if abs(ask - entry.price) > distance * rules.max_price_drift:
                    reject("price_drift")
                    continue
                prices = {**last_close, **{s: p for s, p in opens.items() if not math.isnan(p)}}
                equity_now, open_risk, by_base = mark(prices)
                if equity_now <= 0:
                    reject("no_capital")
                    continue
                budgets = {
                    "trade": equity_now * rules.risk_per_trade,
                    "open_risk": equity_now * rules.max_open_risk - open_risk,
                }
                if brakes:
                    ref_day, ref_week = reference(i, bars_per_day), reference(i, bars_per_week)
                    budgets["daily"] = (
                        ref_day * rules.daily_loss - (ref_day - equity_now) - open_risk
                    )
                    budgets["weekly"] = (
                        ref_week * rules.weekly_loss - (ref_week - equity_now) - open_risk
                    )
                    above_floor = equity_now - peak * (1 - rules.max_drawdown)
                    budgets["drawdown"] = above_floor - open_risk
                    if not positions and above_floor < budgets["trade"] * STUCK_SHARE:
                        # Flat with no room above the floor: live, entries stop until a reset.
                        halts["stuck"] += 1
                        locked_until = i + pause_bars
                        reject("budget_drawdown")
                        continue
                binding = min(budgets, key=lambda k: budgets[k])
                if budgets[binding] <= 0:
                    reject(f"budget_{binding}")
                    continue
                room = equity_now * rules.max_asset_exposure - by_base.get(bases[source.symbol], 0)
                if room <= 0:
                    reject("max_exposure")
                    continue
                available = cash - equity_now * rules.cash_reserve
                if available <= 0:
                    reject("no_cash")
                    continue
                limit = ask * (1 + rules.max_entry_slippage)
                if entry.stop >= limit:
                    reject("below_stop")
                    continue
                if entry.take_profit is not None and entry.take_profit <= ask:
                    reject("target_reached")
                    continue
                size = size_position(
                    SizeRequest(
                        limit_price=_dec(limit),
                        stop=_dec(entry.stop),
                        risk_budget=_dec(budgets[binding]),
                        notional_cap=_dec(min(equity_now * rules.max_notional, room)),
                        cash=_dec(available),
                        fee_rate=rules.sizing_fee,
                        stop_slippage=rules.sizing_stop_slippage,
                    ),
                    symbol_rules[source.symbol],
                )
                if size.quantity == 0:
                    reject("below_minimum")
                    continue
                quantity = float(size.quantity)
                fill = ask * (1 + slip)
                cost = quantity * fill
                cash -= cost
                fees += quantity * fee * fill
                held = quantity * (1 - fee)
                positions[entry.stream] = _Position(
                    stream=entry.stream,
                    symbol=source.symbol,
                    base=bases[source.symbol],
                    quantity=held,
                    entry_price=fill,
                    entry_index=i,
                    entry_time=times[i],
                    cost=cost,
                    risk=float(size.risk),
                    stop=entry.stop,
                    take_profit=entry.take_profit,
                    trailing_pct=entry.trailing_pct,
                )
                if entry.stop >= ask_open * (1 - hs):  # the stop would trigger at once
                    close_position(
                        entry.stream, i, ask_open * (1 - hs) * (1 - slip), "unprotectable"
                    )

        # ---------------------------------------------------------------- resting orders
        for stream in list(positions):
            position = positions[stream]
            symbol = position.symbol
            low = path.low[symbol][i]
            if math.isnan(low):
                continue
            high = path.high[symbol][i]
            opened = path.open[symbol][i]
            target = position.take_profit
            target_hit = target is not None and high >= target * tp_buffer
            if target_hit and target is not None and opened >= target * tp_buffer:
                close_position(stream, i, target, "take_profit")
            elif low <= position.stop:
                trigger = position.stop if opened >= position.stop else opened
                close_position(stream, i, trigger * (1 - stop_slip), "stop")
            elif target_hit and target is not None:
                close_position(stream, i, target, "take_profit")

        # ---------------------------------------------------------------- at the close
        for symbol, closes in path.close.items():
            price = closes[i]
            if not math.isnan(price):
                last_close[symbol] = price
        close_time = times[i] + pd.Timedelta(seconds=path.timeframe.seconds)
        for stream, position in positions.items():
            symbol = position.symbol
            close = path.close[symbol][i]
            if math.isnan(close):
                continue
            if position.trailing_pct is not None and not math.isnan(position.trailing_pct):
                bid = close * (1 - hs)
                high_bid = path.high[symbol][i] * (1 - hs)
                position.trail_high = max(position.trail_high or high_bid, high_bid)
                candidate = position.trail_high * (1 - position.trailing_pct / HUNDRED)
                if position.stop * (1 + rules.trail_min_move) < candidate < bid:
                    position.stop = candidate
            limit_seconds = max_seconds[stream]
            if limit_seconds is not None and stream not in pending_exits:
                held_seconds = (close_time - position.entry_time).total_seconds()
                if held_seconds >= limit_seconds:
                    pending_exits[stream] = "time"
        value, _, _ = mark(last_close)
        equity[i] = value
        invested = value - cash
        exposure[i] = invested / value if value > 0 else 0.0

        # ---------------------------------------------------------------- loss limits
        if i == locked_until:
            peak = value  # resumed by hand: the reset starts a new peak
        if i >= locked_until:
            peak = max(peak, value)
        if brakes:
            if i >= locked_until and value <= peak * (1 - rules.max_drawdown):
                halts["drawdown"] += 1
                locked_until = i + pause_bars
            ref_day, ref_week = reference(i, bars_per_day), reference(i, bars_per_week)
            weekly_breach = ref_week - value >= ref_week * rules.weekly_loss
            daily_breach = ref_day - value >= ref_day * rules.daily_loss
            halted = i < halted_until
            if weekly_breach and not (halted and halt_reason == "weekly"):
                halts["weekly"] += 1
                halted_until = max(i + bars_per_week, halted_until)
                halt_reason = "weekly"
            elif daily_breach and not halted:
                halts["daily"] += 1
                halted_until = i + bars_per_day
                halt_reason = "daily"

        # ---------------------------------------------------------------- new signals
        for number, (price, entry, exit_, stop, target, trailing) in events.get(i, ()):
            if exit_ and number in positions:
                pending_exits.setdefault(number, "signal")
            elif entry and number not in positions:
                if any(e.stream == number for e in pending_entries):
                    continue
                pending_entries.append(
                    _Entry(
                        stream=number,
                        price=float(price),
                        stop=float(stop),
                        take_profit=None if math.isnan(target) else float(target),
                        trailing_pct=None if math.isnan(trailing) else float(trailing),
                    )
                )

    # Positions still open at the end: closed at the bid of the last close, as valued.
    for stream in list(positions):
        position = positions[stream]
        price = last_close.get(position.symbol, position.entry_price)
        close_position(stream, n - 1, price * (1 - hs), "end")
    closes_index = times + pd.Timedelta(seconds=path.timeframe.seconds)
    return BacktestResult(
        equity=pd.Series(equity, index=closes_index, name="equity"),
        exposure=pd.Series(exposure, index=closes_index, name="exposure"),
        trades=trades,
        initial=initial,
        rejected=rejected,
        halts=halts,
        fees=fees,
    )
