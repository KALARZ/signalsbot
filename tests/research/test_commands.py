"""Candle cache, period parsing and the single backtest of ``ksb backtest`` and /backtest."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from ksb import cli
from ksb.config.settings import Settings
from ksb.core.enums import Timeframe
from ksb.execution.adapters.base import MAX_CANDLES, Candle
from ksb.research.commands import parse_period, single_backtest
from ksb.research.data import CandleCache, HistoricalBars, gaps, history_symbol

T0 = datetime.fromisoformat("2024-01-01T00:00:00+00:00")
BASKET = ["BTC/USDC", "ETH/USDC"]


def _candles(start: datetime, timeframe: Timeframe, n: int, seed: int) -> list[Candle]:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0002, 0.01, n) + 0.004 * np.sin(np.arange(n) / 50)))
    step = timedelta(seconds=timeframe.seconds)
    found = []
    previous = 100.0
    for k, price in enumerate(close.tolist()):
        high, low = max(previous, price) * 1.003, min(previous, price) * 0.997
        found.append(
            Candle(
                open_time=start + k * step,
                open=Decimal(repr(round(previous, 6))),
                high=Decimal(repr(round(high, 6))),
                low=Decimal(repr(round(low, 6))),
                close=Decimal(repr(round(price, 6))),
                volume=Decimal(1000 + k % 7),
            )
        )
        previous = price
    return found


class FakeSource:
    """Closed bars by (symbol, timeframe), served like the exchange: from start, at most limit."""

    def __init__(self, series: dict[tuple[str, Timeframe], list[Candle]]) -> None:
        self.series = series
        self.calls: list[tuple[str, Timeframe, datetime | None]] = []

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        *,
        start: datetime | None = None,
        limit: int = MAX_CANDLES,
    ) -> list[Candle]:
        self.calls.append((symbol, timeframe, start))
        bars = self.series.get((symbol, timeframe), [])
        if start is not None:
            bars = [c for c in bars if c.open_time >= start]
        return bars[:limit]


def _hourly_and_4h(symbol: str, days: int, seed: int) -> dict[tuple[str, Timeframe], list[Candle]]:
    hourly = _candles(T0, Timeframe.H1, days * 24, seed)
    four = []
    for k in range(0, len(hourly) - 3, 4):
        group = hourly[k : k + 4]
        four.append(
            Candle(
                open_time=group[0].open_time,
                open=group[0].open,
                high=max(c.high for c in group),
                low=min(c.low for c in group),
                close=group[-1].close,
                volume=sum((c.volume for c in group), Decimal(0)),
            )
        )
    return {(symbol, Timeframe.H1): hourly, (symbol, Timeframe.H4): four}


def _settings(tmp_path: Path, **strategies: dict[str, object]) -> Settings:
    return Settings.model_validate(
        {
            "symbols": BASKET,
            "timeframes": ["1h", "4h", "1d"],
            "strategies": strategies or {"trend": {"kind": "ema_adx_trend", "timeframes": ["4h"]}},
            "research": {"data_dir": str(tmp_path / "candles"), "reports_dir": str(tmp_path)},
        }
    )


@pytest.fixture
def source() -> FakeSource:
    series = {}
    for number, coin in enumerate(("BTC", "ETH")):
        series.update(_hourly_and_4h(f"{coin}/USDT", days=400, seed=number))
    return FakeSource(series)


# ---------------------------------------------------------------------- cache


def test_the_cache_pages_through_the_history_and_resumes_after_the_last_bar(
    tmp_path: Path, source: FakeSource
) -> None:
    cache = CandleCache(tmp_path)
    everything = source.series[("BTC/USDT", Timeframe.H1)]
    source.series[("BTC/USDT", Timeframe.H1)] = everything[:2500]
    first = cache.update(source, "BTC/USDT", Timeframe.H1, since=T0)
    assert len(first) == 2500
    assert [call[2] for call in source.calls] == [
        T0,
        T0 + timedelta(hours=1000),
        T0 + timedelta(hours=2000),
    ]

    source.series[("BTC/USDT", Timeframe.H1)] = everything
    source.calls.clear()
    again = cache.update(source, "BTC/USDT", Timeframe.H1, since=T0)
    assert source.calls[0][2] == T0 + timedelta(hours=2500)  # only what is new
    assert len(again) == len(everything)
    assert again.index.is_unique and again.index.is_monotonic_increasing
    assert cache.path("BTC/USDT", Timeframe.H1).name == "BTCUSDT_1h.parquet"
    pd.testing.assert_frame_equal(cache.load("BTC/USDT", Timeframe.H1), again)


def test_gaps_and_history_symbols() -> None:
    index = pd.date_range("2024-01-01", periods=10, freq="1h", tz="UTC").delete([3, 4, 7])
    frame = pd.DataFrame({"close": 1.0}, index=index)
    found = gaps(frame, Timeframe.H1)
    assert [(g.start, g.bars) for g in found] == [
        (index[2] + pd.Timedelta(hours=1), 2),
        (
            index[4] + pd.Timedelta(hours=1),
            1,
        ),
    ]
    assert history_symbol("SOL/USDC", "USDT") == "SOL/USDT"
    assert history_symbol("SOL/USDC", None) == "SOL/USDC"


def test_missing_history_asks_for_the_download(tmp_path: Path) -> None:
    market = HistoricalBars(CandleCache(tmp_path), "USDT")
    with pytest.raises(LookupError, match="ksb data download"):
        market.bars("BTC/USDC", Timeframe.H1)


# ---------------------------------------------------------------------- periods


@pytest.mark.parametrize(
    ("text", "offset"),
    [
        ("30d", pd.DateOffset(days=30)),
        ("30g", pd.DateOffset(days=30)),
        ("12w", pd.DateOffset(weeks=12)),
        ("12s", pd.DateOffset(weeks=12)),
        ("6m", pd.DateOffset(months=6)),
        ("2y", pd.DateOffset(years=2)),
        ("2A", pd.DateOffset(years=2)),
    ],
)
def test_periods_in_days_weeks_months_and_years(text: str, offset: pd.DateOffset) -> None:
    assert parse_period(text) == offset


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("3d", "troppo corto"),
        ("11y", "troppo lungo"),
        ("sei mesi", "non valido"),
        ("6", "non valido"),
    ],
)
def test_bad_periods_are_refused(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_period(text)


# ---------------------------------------------------------------------- single backtest


def test_a_backtest_updates_only_the_series_it_needs_and_trades_only_in_its_period(
    tmp_path: Path, source: FakeSource
) -> None:
    run = single_backtest(_settings(tmp_path), "trend", "btc", "4h", "6m", source=source)

    fetched = {(symbol, timeframe) for symbol, timeframe, _ in source.calls}
    assert fetched == {("BTC/USDT", Timeframe.H1), ("BTC/USDT", Timeframe.H4)}
    assert run.symbols == ["BTC/USDC"]
    assert run.history == "USDT"
    assert run.end == pd.Timestamp(T0) + pd.Timedelta(days=400)
    assert run.start == run.end - pd.DateOffset(months=6)
    assert run.result.equity.index[0] == run.start
    assert run.result.equity.iloc[0] == 10_000.0
    trades = run.result.trades_frame()
    assert not trades.empty
    assert (trades["entry_time"] >= run.start).all()


def test_all_symbols_of_the_basket(tmp_path: Path, source: FakeSource) -> None:
    run = single_backtest(_settings(tmp_path), "trend", "tutti", "4h", "3m", source=source)
    assert run.symbols == BASKET
    assert set(run.result.trades_frame()["symbol"]) <= set(BASKET)


@pytest.mark.parametrize(
    ("strategy", "symbol", "timeframe", "message"),
    [
        ("nope", "BTC", "4h", "strategia sconosciuta 'nope' \\(disponibili: momentum, trend\\)"),
        ("trend", "SOL", "4h", "SOL/USDC non è tra i simboli della strategia trend"),
        ("trend", "BTC", "7h", "timeframe non valido '7h' \\(usa 1h, 2h, 4h"),
        ("trend", "BTC", "15m", "timeframe non valido '15m'"),
        ("momentum", "BTC", "1d", "strategia momentum sul 1d"),
    ],
)
def test_bad_requests_are_refused_with_the_reason(
    tmp_path: Path, source: FakeSource, strategy: str, symbol: str, timeframe: str, message: str
) -> None:
    settings = _settings(
        tmp_path,
        trend={"kind": "ema_adx_trend", "timeframes": ["4h"]},
        momentum={"kind": "mtf_momentum", "timeframes": ["4h"]},
    )
    with pytest.raises(ValueError, match=message):
        single_backtest(settings, strategy, symbol, timeframe, "6m", source=source)


def test_a_period_longer_than_the_history_is_refused(tmp_path: Path, source: FakeSource) -> None:
    with pytest.raises(ValueError, match="storico insufficiente"):
        single_backtest(_settings(tmp_path), "trend", "BTC", "4h", "2y", source=source)


def test_without_candles_the_backtest_asks_for_the_download(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="ksb data download"):
        single_backtest(_settings(tmp_path), "trend", "BTC", "4h", "6m")


@pytest.fixture
def quiet_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "configure_logging", lambda **_: None)  # no global logging changes


@pytest.mark.usefixtures("quiet_cli")
def test_the_command_prints_the_report_and_draws_the_chart(
    tmp_path: Path, source: FakeSource, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    single_backtest(settings, "trend", "BTC", "4h", "6m", source=source)  # fills the cache
    config = tmp_path / "settings.yaml"
    config.write_text(yaml.safe_dump(settings.model_dump(mode="json")), encoding="utf-8")
    chart = tmp_path / "chart.png"

    code = cli.main(
        ["--config", str(config), "backtest", "trend", "BTC", "4h", "6m", "--chart", str(chart)]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert out.startswith("Backtest trend [4h]\nBTC/USDC · dal ")
    assert "candele USDT" in out and "Sharpe" in out and "non una prova out-of-sample" in out
    assert chart.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.usefixtures("quiet_cli")
def test_the_command_refuses_with_exit_code_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "settings.yaml"
    config.write_text(yaml.safe_dump(_settings(tmp_path).model_dump(mode="json")), encoding="utf-8")
    code = cli.main(["--config", str(config), "backtest", "trend", "BTC", "4h", "1d"])
    assert code == 2
    assert "Rifiutato: periodo troppo corto" in capsys.readouterr().err
