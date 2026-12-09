"""Backtest engine: fills, costs, sizing and timing on hand-made bars."""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from ksb.config.settings import Settings
from ksb.core.enums import Timeframe
from ksb.portfolio import equity
from ksb.research import backtest
from ksb.research.backtest import Costs, ExecutionPath, Rules, Stream, run_backtest
from ksb.risk.sizing import unit_loss

T0 = pd.Timestamp("2024-01-01", tz="UTC")
HOUR = pd.Timedelta(hours=1)
BTC, ETH = "BTC/USDC", "ETH/USDC"
NO_COSTS = Costs(fee=0.0, half_spread=0.0, slippage=0.0, stop_slippage=0.0)
FEE_ONLY = Costs(fee=0.001, half_spread=0.0, slippage=0.0, stop_slippage=0.0)
FLAT = (100.0, 100.0, 100.0, 100.0)


def _bars(rows: list[tuple[float, float, float, float]], step: pd.Timedelta = HOUR) -> pd.DataFrame:
    index = pd.DatetimeIndex([T0 + k * step for k in range(len(rows))])
    data = np.array(rows, dtype="float64")
    return pd.DataFrame(
        {
            "open": data[:, 0],
            "high": data[:, 1],
            "low": data[:, 2],
            "close": data[:, 3],
            "volume": 1.0,
        },
        index=index,
    )


def _path(**symbols: list[tuple[float, float, float, float]]) -> ExecutionPath:
    frames = {f"{name}/USDC": _bars(rows) for name, rows in symbols.items()}
    return ExecutionPath.build(frames, Timeframe.H1)


def _stream(
    symbol: str,
    signals: dict[int, dict[str, float | bool]],
    *,
    bars: int,
    strategy: str = "test",
    timeframe: Timeframe = Timeframe.H1,
    prices: list[float] | None = None,
    max_bars: int | None = None,
) -> Stream:
    step = pd.Timedelta(seconds=timeframe.seconds)
    index = pd.DatetimeIndex([T0 + k * step for k in range(bars)])
    frame = pd.DataFrame(
        {
            "price": prices or [100.0] * bars,
            "entry": False,
            "exit": False,
            "stop": np.nan,
            "take_profit": np.nan,
            "trailing_pct": np.nan,
        },
        index=index,
    )
    for row, values in signals.items():
        for column, value in values.items():
            frame.loc[index[row], column] = value
    return Stream(strategy, symbol, timeframe, frame, max_bars)


def _rules(**overrides: object) -> Rules:
    rules = Rules.from_settings(Settings(symbols=[BTC, ETH]))
    return rules if not overrides else Rules(**{**rules.__dict__, **overrides})  # type: ignore[arg-type]


def _run(streams: list[Stream], path: ExecutionPath, costs: Costs = FEE_ONLY, **kwargs: object):  # type: ignore[no-untyped-def]
    return run_backtest(streams, path, rules=_rules(), costs=costs, initial=10_000.0, **kwargs)  # type: ignore[arg-type]


def _expected_quantity(limit: float, stop: float, budget: float) -> float:
    loss = unit_loss(Decimal(repr(limit)), Decimal(repr(stop)), Decimal("0.001"), Decimal("0.005"))
    return float(Decimal(repr(budget)) / loss)


def test_an_entry_fills_at_the_next_open_sized_from_the_stop_and_stops_out() -> None:
    path = _path(BTC=[FLAT, (100, 101, 99, 100), (100, 100, 94, 95), FLAT])
    result = _run([_stream(BTC, {0: {"entry": True, "stop": 95.0}}, bars=4)], path)

    (trade,) = result.trades
    quantity = _expected_quantity(limit=100.5, stop=95.0, budget=100.0)  # 1% of 10,000
    assert trade.entry_time == T0 + HOUR  # read at the close of bar 0, executed at the next open
    assert trade.entry_price == 100.0
    assert trade.quantity == pytest.approx(quantity * 0.999, rel=1e-6)  # fee taken in the base
    assert trade.cost == pytest.approx(quantity * 100.0, rel=1e-6)
    assert (trade.reason, trade.exit_time, trade.exit_price) == ("stop", T0 + 2 * HOUR, 95.0)
    assert trade.pnl == pytest.approx(quantity * 0.999 * 95 * 0.999 - quantity * 100, rel=1e-6)
    assert trade.pnl > -100.0  # the sizing assumed a worse fill: the loss stays within 1%
    assert result.equity.iloc[-1] == pytest.approx(10_000 + trade.pnl)


def test_a_gap_below_the_stop_fills_at_the_open_minus_slippage() -> None:
    costs = Costs(fee=0.0, half_spread=0.0, slippage=0.0, stop_slippage=0.01)
    path = _path(BTC=[FLAT, FLAT, (90, 91, 89, 90), FLAT])
    result = _run([_stream(BTC, {0: {"entry": True, "stop": 95.0}}, bars=4)], path, costs)

    (trade,) = result.trades
    assert trade.reason == "stop"
    assert trade.exit_price == pytest.approx(90 * 0.99)


def test_spread_and_slippage_are_paid_on_both_sides() -> None:
    costs = Costs(fee=0.0, half_spread=0.001, slippage=0.002, stop_slippage=0.0)
    path = _path(BTC=[FLAT, FLAT, FLAT, FLAT, FLAT])
    stream = _stream(BTC, {0: {"entry": True, "stop": 95.0}, 2: {"exit": True}}, bars=5)
    (trade,) = _run([stream], path, costs).trades

    assert trade.entry_price == pytest.approx(100 * 1.001 * 1.002)
    assert (trade.reason, trade.exit_time) == ("signal", T0 + 3 * HOUR)
    assert trade.exit_price == pytest.approx(100 * 0.999 * 0.998)


def test_take_profit_and_the_stop_first_when_both_are_reached_in_one_bar() -> None:
    signal = {0: {"entry": True, "stop": 95.0, "take_profit": 110.0}}
    target = _run(
        [_stream(BTC, signal, bars=4)], _path(BTC=[FLAT, FLAT, (100, 111, 99, 105), FLAT])
    )
    both = _run([_stream(BTC, signal, bars=4)], _path(BTC=[FLAT, FLAT, (100, 111, 94, 100), FLAT]))

    assert [(t.reason, t.exit_price) for t in target.trades] == [("take_profit", 110.0)]
    assert [(t.reason, t.exit_price) for t in both.trades] == [("stop", 95.0)]


def test_a_trailing_stop_moves_after_the_close_and_executes_later() -> None:
    path = _path(BTC=[FLAT, FLAT, (100, 120, 100, 118), (118, 119, 113, 114), FLAT])
    stream = _stream(BTC, {0: {"entry": True, "stop": 95.0, "trailing_pct": 5.0}}, bars=5)
    (trade,) = _run([stream], path, NO_COSTS).trades

    assert (trade.reason, trade.exit_time) == ("stop", T0 + 3 * HOUR)
    assert trade.exit_price == pytest.approx(120 * 0.95)


def test_a_longer_timeframe_acts_only_after_its_bar_has_closed() -> None:
    path = _path(BTC=[FLAT] * 10)
    stream = _stream(BTC, {0: {"entry": True, "stop": 95.0}}, bars=2, timeframe=Timeframe.H4)
    (trade,) = _run([stream], path).trades

    assert trade.entry_time == T0 + 4 * HOUR  # the 4h bar opened at T0 closes at T0 + 4h


def test_open_risk_never_exceeds_its_limit() -> None:
    path = _path(BTC=[FLAT] * 4, ETH=[FLAT] * 4)
    streams = [
        _stream(symbol, {0: {"entry": True, "stop": 95.0}}, bars=4, strategy=name)
        for name in ("a", "b")
        for symbol in (BTC, ETH)
    ]
    trades = _run(streams, path, NO_COSTS).trades

    assert len(trades) == 4  # all four entered, closed at the end
    # Open risk as the Risk Manager values it: down to the stop, with its slippage and fees.
    open_risk = sum(t.quantity * 0.999 * (100 - 95 * 0.995) for t in trades)
    assert 285.0 < open_risk <= 300.0  # 3% of 10,000; sizing assumes a worse fill, so a bit less
    assert trades[-1].quantity < trades[0].quantity / 2  # the last one gets what is left


def test_one_position_per_strategy_and_symbol() -> None:
    path = _path(BTC=[FLAT] * 5)
    stream = _stream(
        BTC, {0: {"entry": True, "stop": 95.0}, 1: {"entry": True, "stop": 96.0}}, bars=5
    )
    result = _run([stream], path)

    assert len(result.trades) == 1
    assert result.trades[0].reason == "end"


def test_the_holding_limit_closes_after_max_bars() -> None:
    path = _path(BTC=[FLAT] * 8)
    stream = _stream(BTC, {0: {"entry": True, "stop": 95.0}}, bars=8, max_bars=3)
    (trade,) = _run([stream], path).trades

    # Opened at the open of bar 1, held 3 bars: closed at the open of bar 4.
    assert (trade.reason, trade.exit_time) == ("time", T0 + 4 * HOUR)


def test_stops_outside_the_allowed_distance_are_refused() -> None:
    path = _path(BTC=[FLAT] * 4)
    too_far = _stream(BTC, {0: {"entry": True, "stop": 70.0}}, bars=4, strategy="far")
    too_close = _stream(BTC, {0: {"entry": True, "stop": 99.9}}, bars=4, strategy="close")
    result = _run([too_far, too_close], path)

    assert result.trades == []
    assert result.rejected == {"stop_distance": 2}


def test_a_daily_loss_beyond_the_limit_blocks_entries_for_a_day() -> None:
    # Two positions, stops at 95, and the market opens at 88: about -4% of equity in an hour.
    after = (88.0, 88.0, 88.0, 88.0)
    rows = [FLAT, FLAT, after] + [after] * 30
    path = _path(BTC=rows, ETH=rows)
    first = [
        _stream(s, {0: {"entry": True, "stop": 95.0}}, bars=len(rows), strategy="a")
        for s in (BTC, ETH)
    ]
    later = _stream(
        BTC,
        {5: {"entry": True, "stop": 84.0}, 27: {"entry": True, "stop": 84.0}},
        bars=len(rows),
        strategy="b",
        prices=[88.0] * len(rows),
    )
    with_brakes = _run([*first, later], path, NO_COSTS)
    without = _run([*first, later], path, NO_COSTS, brakes=False)

    assert with_brakes.halts == {"daily": 1, "weekly": 0, "drawdown": 0, "stuck": 0}
    assert with_brakes.rejected.get("halted") == 1  # bar 5: blocked; bar 27: a day later, open
    assert [t.entry_time for t in with_brakes.trades if t.strategy == "b"] == [T0 + 28 * HOUR]
    assert [t.entry_time for t in without.trades if t.strategy == "b"] == [T0 + 6 * HOUR]
    assert without.halts == {"daily": 0, "weekly": 0, "drawdown": 0, "stuck": 0}


def test_flat_just_above_the_drawdown_floor_counts_as_the_lock() -> None:
    # A gap takes the account to about -14.9%: above the -15% lock, but with less
    # room left than half a trade. Live the bot locks there as at the floor.
    low = (8.0, 8.0, 8.0, 8.0)
    rows = [FLAT, FLAT, low] + [low] * 360
    path = _path(BTC=rows)
    entries = {0: {"entry": True, "stop": 95.0}}
    for bar in (175, 200, 350):
        entries[bar] = {"entry": True, "stop": 7.6}
    prices = [100.0] * 3 + [8.0] * (len(rows) - 3)
    result = _run([_stream(BTC, entries, bars=len(rows), prices=prices)], path, NO_COSTS)

    first, last = result.trades
    equity = 10_000 + first.pnl
    assert 8_500 < equity < 8_500 + 0.005 * equity  # the scenario: just above the floor
    # The 7-day loss limit first; then, flat near the floor, the "stuck" lock for 7 days.
    assert result.halts == {"daily": 0, "weekly": 1, "drawdown": 0, "stuck": 1}
    assert result.rejected == {"budget_drawdown": 1, "halted": 1}  # bars 175 and 200
    # Resumed with a new peak, as after a manual reset: the entry of bar 350 passes.
    assert (last.entry_time, last.reason) == (T0 + 351 * HOUR, "end")


def test_the_backtest_locks_near_the_drawdown_floor_where_the_bot_does() -> None:
    assert float(equity.STUCK_SHARE) == backtest.STUCK_SHARE


def test_equity_values_positions_at_the_bid_net_of_the_selling_fee() -> None:
    costs = Costs(fee=0.001, half_spread=0.001, slippage=0.0, stop_slippage=0.0)
    path = _path(BTC=[FLAT, FLAT, (100, 110, 100, 110)])
    result = _run([_stream(BTC, {0: {"entry": True, "stop": 95.0}}, bars=3)], path, costs)

    (trade,) = result.trades
    cash = 10_000 - trade.cost
    expected = cash + trade.quantity * 110 * 0.999 * 0.999
    assert result.equity.iloc[-1] == pytest.approx(expected)
    assert result.equity.index[0] == T0 + HOUR  # equity is stamped at each bar's close
