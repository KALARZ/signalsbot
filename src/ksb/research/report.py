"""Reports of the research runs: Markdown in Italian, PNG charts.

``write_study`` documents a walk-forward run (``ksb walkforward``); ``backtest_text``
and ``equity_chart`` serve the single backtest (``ksb backtest`` and ``/backtest``).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")  # files only: no display on the server

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib import dates as _dates
from matplotlib import ticker
from matplotlib.colors import LinearSegmentedColormap

from ksb.research import metrics
from ksb.research.backtest import BacktestResult, Costs
from ksb.research.metrics import Metrics
from ksb.research.study import MAX_CORRELATION, Study
from ksb.research.walkforward import MIN_IN_SAMPLE_TRADES, WalkForward

mdates: Any = _dates  # matplotlib.dates has no type hints

# Chart style: one categorical order by strategy (never by rank), recessive chrome.
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
INK, INK_2, GRID, AXIS, NEUTRAL = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#9c9c9c"
DPI = 200

REJECTION_TEXT = {
    "no_price": "nessun prezzo all'apertura",
    "halted": "ingressi bloccati da un limite di perdita",
    "open_position": "posizione già aperta",
    "max_positions": "numero massimo di posizioni raggiunto",
    "stop_distance": "stop fuori dalla distanza ammessa (0,3-20% del prezzo)",
    "price_drift": "prezzo già lontano dal segnale",
    "no_capital": "equity esaurita",
    "budget_trade": "rischio per trade esaurito",
    "budget_open_risk": "rischio aperto massimo (3%) già impegnato",
    "budget_daily": "margine dal limite di perdita a 24 ore esaurito",
    "budget_weekly": "margine dal limite di perdita a 7 giorni esaurito",
    "budget_drawdown": "margine dal limite di drawdown esaurito",
    "max_exposure": "esposizione massima sulla moneta",
    "no_cash": "liquidità insufficiente",
    "below_stop": "stop sopra il prezzo d'ingresso",
    "target_reached": "take profit già raggiunto",
    "below_minimum": "dimensione sotto il minimo dell'exchange",
}
HALT_TEXT = {
    "daily": "limite di perdita a 24 ore",
    "weekly": "limite di perdita a 7 giorni",
    "drawdown": "blocco per drawdown",
    "stuck": "blocco a meno di mezzo trade dal limite di drawdown",
}


# -------------------------------------------------------------------------- numbers


_SWAP = str.maketrans({",": ".", ".": ","})


def _it(text: str) -> str:
    """English digits to Italian: 1,234.5 -> 1.234,5."""
    return text.translate(_SWAP)


def pct(value: float, places: int = 1, *, sign: bool = False) -> str:
    if value is None or math.isnan(value):
        return "n/d"
    if math.isinf(value):
        return "∞"
    return _it(f"{value * 100:{'+' if sign else ''},.{places}f}%")


def num(value: float, places: int = 2) -> str:
    if value is None or math.isnan(value):
        return "n/d"
    if math.isinf(value):
        return "∞" if value > 0 else "-∞"
    return _it(f"{value:,.{places}f}")


def day(moment: pd.Timestamp) -> str:
    return f"{moment:%d/%m/%Y}"


def table(header: Sequence[str], rows: Iterable[Sequence[str]], align: str = "") -> str:
    """A Markdown table; ``align`` has one letter per column (l or r, default r but the first)."""
    marks = [
        ":--" if (align[i] if i < len(align) else ("l" if i == 0 else "r")) == "l" else "--:"
        for i in range(len(header))
    ]
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join(marks) + "|"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def rejections(counts: dict[str, int], limit: int = 5) -> str:
    if not counts:
        return "nessuno"
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
    return "; ".join(f"{REJECTION_TEXT.get(k, k)} {v}" for k, v in top)


def halts(counts: dict[str, int]) -> str:
    fired = [f"{HALT_TEXT.get(k, k)} {v}" for k, v in counts.items() if v]
    return "; ".join(fired) if fired else "nessuno"


def yearly(equity: pd.Series) -> pd.Series:
    """Return of each calendar year; the first and the last may be partial."""
    ends = equity.groupby(equity.index.year).last()
    starts = ends.shift(1)
    starts.iloc[0] = equity.iloc[0]
    return ends / starts - 1


def metric_rows(columns: Sequence[Metrics | dict[str, float]]) -> list[list[str]]:
    """Rows of the usual figures, one column per period (a Metrics or a dict of means)."""

    def get(column: Metrics | dict[str, float], key: str) -> float:
        return float(column[key] if isinstance(column, dict) else getattr(column, key))

    spec: list[tuple[str, str, Any]] = [
        ("ROI", "roi", lambda v: pct(v, sign=True)),
        ("CAGR", "cagr", lambda v: pct(v, sign=True)),
        ("Sharpe", "sharpe", num),
        ("Sortino", "sortino", num),
        ("Calmar", "calmar", num),
        ("Max drawdown", "max_drawdown", pct),
        ("Profit factor", "profit_factor", num),
        ("Win rate", "win_rate", lambda v: pct(v, 0)),
        ("Trade", "trades", lambda v: num(v, 0 if float(v).is_integer() else 1)),
        ("Esposizione media", "exposure", pct),
        ("Rendimento medio per trade", "avg_trade", lambda v: pct(v, 2, sign=True)),
        ("Risultato medio in R", "avg_r", lambda v: num(v, 2)),
        ("Giorni medi in posizione", "avg_days_held", lambda v: num(v, 1)),
    ]
    return [[label, *(fmt(get(c, key)) for c in columns)] for label, key, fmt in spec]


# -------------------------------------------------------------------------- charts


def _style(ax: Any) -> None:
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
    ax.tick_params(colors=INK_2, labelsize=9)
    ax.yaxis.label.set_color(INK_2)


def _spread(values: Sequence[float], gap: float) -> list[float]:
    """Positions at least ``gap`` apart, in the same order, each near its value."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    pos = [values[i] for i in order]
    for _ in range(200):
        moved = False
        for k in range(1, len(pos)):
            overlap = gap - (pos[k] - pos[k - 1])
            if overlap > 1e-6:
                pos[k - 1] -= overlap / 2
                pos[k] += overlap / 2
                moved = True
        if not moved:
            break
    out = [0.0] * len(values)
    for k, i in enumerate(order):
        out[i] = pos[k]
    return out


def _end_labels(ax: Any, items: Sequence[tuple[pd.Series, str, str]]) -> None:
    """A dot and a text at the end of each line; crowded texts are moved apart."""
    for series, _, color in items:
        ax.plot(series.index[-1], series.iloc[-1], "o", color=color, markersize=4)
    ax.figure.canvas.draw()  # the final scale and limits
    to_points = 72 / ax.figure.dpi
    x0 = ax.get_xlim()[0]
    ends = [float(ax.transData.transform((x0, s.iloc[-1]))[1]) * to_points for s, _, _ in items]
    for (series, text, _), end, at in zip(items, ends, _spread(ends, 10.5), strict=True):
        ax.annotate(
            text,
            (series.index[-1], series.iloc[-1]),
            xytext=(6, at - end),
            textcoords="offset points",
            va="center",
            fontsize=8,
            color=INK,
        )


class _ItalianScalar(ticker.ScalarFormatter):
    """Matplotlib's labels (same decimals on every tick) with Italian separators."""

    def __call__(self, x: float, pos: int | None = None) -> str:
        return _it(super().__call__(x, pos))


def _number_axis(ax: Any, *, log: bool) -> None:
    """Italian tick labels; on a log scale ticks at 1, 2 and 5 of each decade."""
    if log:
        ax.set_yscale("log")
        ax.yaxis.set_major_locator(ticker.LogLocator(subs=(1.0, 2.0, 5.0)))
        ax.yaxis.set_minor_formatter(ticker.NullFormatter())
        ax.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: _it(f"{v:,g}")))
    else:
        scalar = _ItalianScalar(useOffset=False)
        scalar.set_scientific(False)
        ax.yaxis.set_major_formatter(scalar)


def _date_axis(ax: Any, index: pd.DatetimeIndex) -> None:
    """Horizontal date ticks, as dense as the span allows."""
    days = (index[-1] - index[0]).days
    locator: Any
    if days >= 3 * 365:
        locator, fmt = mdates.YearLocator(), "%Y"
    elif days >= 365:
        locator, fmt = mdates.MonthLocator(bymonth=(1, 4, 7, 10)), "%m/%Y"
    elif days >= 90:
        locator, fmt = mdates.MonthLocator(), "%m/%Y"
    else:
        locator, fmt = mdates.AutoDateLocator(minticks=4, maxticks=8), "%d/%m"
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mdates.DateFormatter(fmt))


def _save(fig: Any, path: Path) -> Path:
    fig.savefig(path, dpi=DPI, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return path


def strategies_chart(study: Study, path: Path) -> Path:
    """Out-of-sample equity of every strategy, from 1, with BTC held as the reference."""
    fig, ax = plt.subplots(figsize=(10, 5.2))
    _style(ax)
    order = list(study.settings.strategies)
    labels: list[tuple[pd.Series, str, str]] = []
    for benchmark in study.benchmarks[:1]:
        line = benchmark.equity / study.initial
        ax.plot(line.index, line, color=NEUTRAL, linewidth=1.2)
        labels.append((line, benchmark.name, NEUTRAL))
    for result in sorted(study.ranked, key=lambda r: order.index(r.name)):
        color = SERIES[order.index(result.name) % len(SERIES)]
        line = result.oos.equity / study.initial
        style = "-" if result.verdict.kept else (0, (4, 2))
        ax.plot(line.index, line, color=color, linewidth=1.6, linestyle=style)
        labels.append((line, result.name, color))
    _number_axis(ax, log=True)
    ax.set_ylabel("valore di 1 investito (scala logaritmica)")
    _date_axis(ax, labels[-1][0].index)
    ax.set_title(
        "Equity out-of-sample (tratteggiate: strategie scartate)",
        loc="left",
        color=INK,
        fontsize=11,
    )
    _end_labels(ax, labels)  # every line named at its end: no legend needed
    return _save(fig, path)


def correlation_chart(correlation: pd.DataFrame, path: Path) -> Path:
    cmap = LinearSegmentedColormap.from_list("blue_red", ["#257de0", "#efefef", "#ec4647"])
    size = 1.2 + 0.9 * len(correlation)
    fig, ax = plt.subplots(figsize=(size + 1.2, size))
    image = ax.imshow(correlation.to_numpy(), cmap=cmap, vmin=-1, vmax=1)
    names = list(correlation.columns)
    ax.set_xticks(range(len(names)), names, fontsize=9, color=INK)
    ax.set_yticks(range(len(names)), names, fontsize=9, color=INK)
    for (i, j), value in np.ndenumerate(correlation.to_numpy()):
        ax.text(j, i, num(value), ha="center", va="center", fontsize=9, color=INK)
    for side in ax.spines.values():
        side.set_visible(False)
    ax.tick_params(length=0)
    bar = fig.colorbar(image, ax=ax, fraction=0.046, pad=0.04)
    bar.outline.set_visible(False)
    bar.ax.tick_params(labelsize=8, colors=INK_2)
    ax.set_title("Correlazione dei rendimenti giornalieri out-of-sample", color=INK, fontsize=11)
    return _save(fig, path)


def equity_chart(
    equity: pd.Series,
    path: Path,
    *,
    title: str,
    name: str = "strategia",
    reference: pd.Series | None = None,
    reference_name: str = "",
) -> Path:
    """Equity (from 1) above its drawdown; ``reference`` in gray on the same scale.

    The scale turns logarithmic when a line grows or falls more than threefold.
    """
    fig, (top, bottom) = plt.subplots(
        2, 1, figsize=(10, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1.2]}
    )
    for ax in (top, bottom):
        _style(ax)
    line = equity / equity.iloc[0]
    lines = [line]
    labels: list[tuple[pd.Series, str, str]] = []
    handles = []
    if reference is not None and not reference.empty:
        base = reference / reference.iloc[0]
        lines.append(base)
        (gray,) = top.plot(base.index, base, color=NEUTRAL, linewidth=1.2, label=reference_name)
        handles.append(gray)
        labels.append((base, num(base.iloc[-1]), NEUTRAL))
    (main,) = top.plot(line.index, line, color=SERIES[0], linewidth=1.6, label=name)
    handles.insert(0, main)
    labels.append((line, num(line.iloc[-1]), SERIES[0]))
    log = max(float(s.max() / s.min()) for s in lines) > 3
    _number_axis(top, log=log)
    top.set_ylabel("valore di 1 investito" + (" (scala logaritmica)" if log else ""))
    if len(handles) > 1:  # above the plot, under the title: never over the lines
        top.legend(
            handles=handles,
            frameon=False,
            fontsize=8,
            loc="lower left",
            bbox_to_anchor=(0, 1.0),
            ncol=len(handles),
            labelcolor=INK,
            borderaxespad=0.2,
        )
    top.set_title(title, loc="left", color=INK, fontsize=11, pad=24 if len(handles) > 1 else 6)
    drawdown = -(1 - equity / equity.cummax())
    bottom.fill_between(drawdown.index, drawdown, 0, color=SERIES[0], alpha=0.12, linewidth=0)
    bottom.plot(drawdown.index, drawdown, color=SERIES[0], linewidth=1.0)
    bottom.set_ylabel("drawdown")
    bottom.yaxis.set_major_formatter(ticker.FuncFormatter(lambda v, _: pct(v, 0)))
    _date_axis(bottom, line.index)
    _end_labels(top, labels)
    return _save(fig, path)


# -------------------------------------------------------------------------- the study


def _strategy_section(result: WalkForward, quote: str) -> list[str]:
    s = result.strategy
    m = result.oos_metrics
    verdict = result.verdict
    lines = [
        f"## {result.name}: {s.title} [{s.timeframe}]",
        "",
        f"Tipo `{s.kind}`; {result.candidates} combinazioni di parametri provate.",
        "",
    ]
    if verdict.kept:
        lines.append(f"**Esito: {verdict.quality}.**")
    else:
        lines.append(f"**Esito: scartata** ({'; '.join(verdict.reasons)}).")
    lines += [
        "",
        f"Finestre out-of-sample senza perdite: {pct(result.stability, 0)}; "
        f"Sharpe OOS / Sharpe IS: {num(result.sharpe_retention)}; "
        f"efficienza walk-forward (CAGR OOS / CAGR IS): {num(result.efficiency)}; "
        f"parametri cambiati {result.param_changes} volte su {len(result.windows) - 1} rinnovi.",
        "",
        table(
            ["", "In-sample (media delle finestre)", "Out-of-sample"],
            metric_rows([result.in_sample_mean, m]),
        ),
        "",
        "ROI e trade in-sample: per finestra di in-sample; out-of-sample: sull'intero periodo.",
        "",
        "Finestre:",
        "",
        table(
            [
                "#",
                "In-sample",
                "Parametri scelti",
                "Sharpe IS",
                "Out-of-sample",
                "ROI OOS",
                "Sharpe OOS",
                "Max DD OOS",
                "Trade OOS",
            ],
            (
                [
                    str(c.window.number),
                    f"{day(c.window.in_start)}-{day(c.window.out_start)}",
                    c.chosen.label,
                    num(c.in_sample.sharpe),
                    f"{day(c.window.out_start)}-{day(c.window.out_end)}",
                    pct(c.out_sample.roi, sign=True) if c.out_sample else "n/d",
                    num(c.out_sample.sharpe) if c.out_sample else "n/d",
                    pct(c.out_sample.max_drawdown) if c.out_sample else "n/d",
                    str(c.out_sample.trades) if c.out_sample else "n/d",
                ]
                for c in result.windows
            ),
            align="rllrlrrrr",
        ),
        "",
        f"Parametri per l'uso dal vivo, scelti con la stessa regola sugli ultimi mesi "
        f"di dati: `{result.current.label}` (Sharpe {num(result.current_in_sample.sharpe)}, "
        f"CAGR {pct(result.current_in_sample.cagr, sign=True)}, "
        f"{result.current_in_sample.trades} trade in quel periodo).",
        "",
        f"Segnali non eseguiti out-of-sample: {rejections(result.oos.rejected)}. "
        f"Commissioni pagate: {num(result.oos.fees, 0)} {quote}.",
        "",
    ]
    return lines


def write_study(study: Study, directory: Path) -> Path:
    """``report.md`` and its charts in ``directory``; returns the report's path."""
    directory.mkdir(parents=True, exist_ok=True)
    settings, research = study.settings, study.settings.research
    limits, costs = settings.risk_limits, study.costs
    quote = settings.quote_asset
    history = study.quote or quote
    strategies_chart(study, directory / "equity.png")
    if len(study.correlation) > 1:
        correlation_chart(study.correlation, directory / "correlation.png")
    lines = [
        "# Analisi walk-forward delle strategie",
        "",
        f"Generato il {datetime.now(UTC):%d/%m/%Y %H:%M} UTC da `ksb walkforward`.",
        "",
        "## Impostazioni",
        "",
        f"- Dati: candele Binance delle coppie {history} (spot), "
        f"dal {day(pd.Timestamp(research.start))} al {day(study.end)}; "
        "ogni ordine è simulato su barre orarie.",
        f"- Paniere: {', '.join(s.split('/')[0] for s in study.symbols)}.",
        f"- Finestre: {research.in_sample_months} mesi in-sample per scegliere i parametri, "
        f"{research.out_of_sample_months} mesi out-of-sample per giudicarli; "
        f"{len(study.windows)} finestre, out-of-sample dal {day(study.start)} al {day(study.end)}.",
        f"- Scelta: Sharpe giornaliero in-sample (almeno {MIN_IN_SAMPLE_TRADES} trade), preso "
        "come il minore tra quello della combinazione e la media delle combinazioni vicine.",
        f"- Costi: commissione {pct(costs.fee, 2)} per esecuzione, "
        f"spread {pct(costs.half_spread * 2, 2)}, slippage {pct(costs.slippage, 2)}, "
        f"slittamento degli stop {pct(costs.stop_slippage, 2)}.",
        f"- Conto nominale {num(study.initial, 0)} {quote}; "
        f"rischio per trade {num(float(limits.risk_per_trade_pct), 1)}%, "
        f"rischio aperto massimo {num(float(limits.max_open_risk_pct), 1)}%, al massimo "
        f"{limits.max_open_positions} posizioni e "
        f"{num(float(limits.max_asset_exposure_pct), 0)}% dell'equity su una moneta, "
        "come il Risk Manager dal vivo.",
        "- Ogni strategia è valutata da sola, senza i limiti di perdita a 24 ore, 7 giorni e "
        "drawdown; il portafoglio in fondo li applica tutti.",
        f"- Scartate: meno di {research.min_trades} trade out-of-sample, rendimento o Sharpe "
        "out-of-sample non positivi, Sharpe out-of-sample sotto il 30% di quello in-sample.",
        "",
        "## Classifica",
        "",
        "Ordine: prima le strategie tenute, poi per media dei posti in Sharpe, Calmar e "
        "quota di finestre senza perdite, tutti out-of-sample.",
        "",
        table(
            [
                "#",
                "Strategia",
                "Esito",
                "CAGR OOS",
                "Sharpe OOS",
                "Calmar OOS",
                "Max DD OOS",
                "Finestre senza perdite",
                "Trade OOS",
                "Esposizione",
                "Sharpe IS",
            ],
            (
                [
                    str(n),
                    f"{r.name} [{r.strategy.timeframe}]",
                    r.verdict.quality,
                    pct(r.oos_metrics.cagr, sign=True),
                    num(r.oos_metrics.sharpe),
                    num(r.oos_metrics.calmar),
                    pct(r.oos_metrics.max_drawdown),
                    pct(r.stability, 0),
                    str(r.oos_metrics.trades),
                    pct(r.oos_metrics.exposure),
                    num(r.in_sample_mean["sharpe"]),
                ]
                for n, r in enumerate(study.ranked, start=1)
            ),
            align="rllrrrrrrrr",
        ),
        "",
    ]
    discarded = [r for r in study.ranked if not r.verdict.kept]
    if discarded:
        lines += ["Scartate:", ""]
        lines += [f"- **{r.name}**: {'; '.join(r.verdict.reasons)}." for r in discarded]
        lines.append("")
    lines += [
        "Riottimizzare ogni sei mesi serve? Gli stessi mesi con i parametri del file di "
        "configurazione (o quelli predefiniti), mai cambiati:",
        "",
        table(
            [
                "Strategia",
                "CAGR walk-forward",
                "Sharpe walk-forward",
                "Max DD walk-forward",
                "CAGR fissi",
                "Sharpe fissi",
                "Max DD fissi",
            ],
            (
                [
                    r.name,
                    pct(r.oos_metrics.cagr, sign=True),
                    num(r.oos_metrics.sharpe),
                    pct(r.oos_metrics.max_drawdown),
                    pct(r.fixed_metrics.cagr, sign=True),
                    num(r.fixed_metrics.sharpe),
                    pct(r.fixed_metrics.max_drawdown),
                ]
                for r in study.ranked
            ),
        ),
        "",
    ]
    lines += _yearly_section(study)
    lines += [
        "Gli stessi mesi senza strategie, agli stessi costi per operazione:",
        "",
        table(
            ["Riferimento", "CAGR", "Sharpe", "Calmar", "Max drawdown", "Esposizione"],
            (
                [
                    b.name,
                    pct(b.metrics.cagr, sign=True),
                    num(b.metrics.sharpe),
                    num(b.metrics.calmar),
                    pct(b.metrics.max_drawdown),
                    pct(b.metrics.exposure),
                ]
                for b in study.benchmarks
            ),
        ),
        "",
        "![Equity out-of-sample](equity.png)",
        "",
    ]
    for result in study.ranked:
        lines += _strategy_section(result, quote)
    if len(study.correlation) > 1:
        names = list(study.correlation.columns)
        lines += [
            "## Correlazione",
            "",
            "Correlazione dei rendimenti giornalieri out-of-sample:",
            "",
            table(
                ["", *names],
                ([a, *(num(study.correlation.loc[a, b]) for b in names)] for a in names),
            ),
            "",
            "![Correlazione](correlation.png)",
            "",
        ]
    lines += _portfolio_section(study, directory, quote)
    path = directory / "report.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _portfolio_section(study: Study, directory: Path, quote: str) -> list[str]:
    lines = ["## Portafoglio", ""]
    if not study.members or study.portfolio is None or study.portfolio_metrics is None:
        return [*lines, "Nessuna strategia tenuta: nessun portafoglio da proporre.", ""]
    chosen = {m.name for m in study.members}
    lines.append(
        "Strategie tenute, in ordine di classifica, saltando quelle con correlazione "
        f"superiore a {num(MAX_CORRELATION, 1)} con una già inclusa: "
        f"**{', '.join(m.name for m in study.members)}**."
    )
    for result in study.ranked:
        if result.verdict.kept and result.name not in chosen:
            close = [
                m.name
                for m in study.members
                if study.correlation.loc[result.name, m.name] > MAX_CORRELATION
            ]
            lines.append(f"Esclusa {result.name}: troppo correlata con {', '.join(close)}.")
    reference = next(iter(study.benchmarks), None)
    equity_chart(
        study.portfolio.equity,
        directory / "portfolio.png",
        title="Portafoglio out-of-sample, con tutti i limiti di perdita del bot",
        name="portafoglio",
        reference=reference.equity if reference else None,
        reference_name=reference.name if reference else "",
    )
    alone = {m.name: r for m in study.members if (r := study.alone(m.name)) is not None}
    members = list(alone)
    rows = metric_rows([study.portfolio_metrics, *(metrics.of_result(alone[n]) for n in members)])
    rows.append(
        [
            "Limiti scattati",
            halts(study.portfolio.halts),
            *(halts(alone[n].halts) for n in members),
        ]
    )
    lines += [
        "",
        "Simulato su un solo conto con tutte le regole del bot, compresi i limiti di perdita "
        "a 24 ore e 7 giorni e il blocco per drawdown (ripreso dopo 7 giorni con un nuovo "
        "picco, come dopo uno sblocco manuale). Accanto, ogni strategia da sola con le stesse "
        "regole: il portafoglio vale la pena solo se fa meglio della migliore da sola.",
        "",
        table(["", "Portafoglio", *(f"{n} da sola" for n in members)], rows),
        "",
        f"Segnali del portafoglio non eseguiti: {rejections(study.portfolio.rejected)}. "
        f"Commissioni pagate: {num(study.portfolio.fees, 0)} {quote}.",
        "",
        "![Portafoglio](portfolio.png)",
        "",
    ]
    return lines + _combinations_section(study)


def _combinations_section(study: Study) -> list[str]:
    if len(study.combinations) < 2:
        return []
    rows = []
    for names, result in study.combinations.items():
        m = metrics.of_result(result)
        locks = result.halts.get("drawdown", 0) + result.halts.get("stuck", 0)
        rows.append((m.calmar, " + ".join(names), m, locks))
    rows.sort(key=lambda row: -row[0])
    return [
        "Tutte le combinazioni delle strategie tenute, con tutti i limiti del bot, in ordine "
        "di Calmar. Attenzione: scegliere la riga migliore è a sua volta un'ottimizzazione "
        "sui dati out-of-sample, quindi i suoi numeri sono ottimistici.",
        "",
        table(
            [
                "Combinazione",
                "CAGR",
                "Sharpe",
                "Max drawdown",
                "Calmar",
                "Trade",
                "Sblocchi manuali",
            ],
            (
                [
                    name,
                    pct(m.cagr, sign=True),
                    num(m.sharpe),
                    pct(m.max_drawdown),
                    num(m.calmar),
                    str(m.trades),
                    str(locks),
                ]
                for _, name, m, locks in rows
            ),
        ),
        "",
        "Sblocchi manuali: blocchi per drawdown, al limite o a meno di mezzo trade da esso, "
        "ognuno ripreso dopo 7 giorni con un nuovo picco come dopo un /resume.",
        "",
    ]


def _yearly_section(study: Study) -> list[str]:
    series = {r.name: yearly(r.oos.equity) for r in study.ranked}
    if study.portfolio is not None:
        series["portafoglio"] = yearly(study.portfolio.equity)
    for benchmark in study.benchmarks:
        series[benchmark.name] = yearly(benchmark.equity)
    years = sorted({year for values in series.values() for year in values.index})
    last = study.end - pd.Timedelta(seconds=1)
    labels = [str(y) if y < last.year else f"{y} (fino al {last:%d/%m})" for y in years]
    return [
        "Rendimento per anno solare, out-of-sample:",
        "",
        table(
            ["", *labels],
            (
                [name, *(pct(values.get(y, math.nan), 0, sign=True) for y in years)]
                for name, values in series.items()
            ),
        ),
        "",
    ]


# -------------------------------------------------------------------------- one backtest


def backtest_text(
    *,
    title: str,
    symbols: Sequence[str],
    start: pd.Timestamp,
    end: pd.Timestamp,
    result: BacktestResult,
    costs: Costs,
    quote: str,
    history: str,
) -> str:
    """The plain-text summary of ``ksb backtest`` and ``/backtest``."""
    m = metrics.of_result(result)
    trades = result.trades_frame()
    reasons = trades["reason"].value_counts().to_dict() if not trades.empty else {}
    exits = {
        "signal": "segnale",
        "stop": "stop",
        "take_profit": "take profit",
        "time": "tempo massimo",
        "end": "aperte a fine periodo",
        "unprotectable": "stop non piazzabile",
    }
    lines = [
        f"Backtest {title}",
        f"{', '.join(symbols)} · dal {day(start)} al {day(end)} · candele {history}",
        "",
        f"ROI {pct(m.roi, sign=True)} · CAGR {pct(m.cagr, sign=True)}",
        f"Sharpe {num(m.sharpe)} · Sortino {num(m.sortino)} · Calmar {num(m.calmar)}",
        f"Max drawdown {pct(m.max_drawdown)}",
        f"Trade {m.trades} · win rate {pct(m.win_rate, 0)} · profit factor {num(m.profit_factor)}",
        f"Esposizione media {pct(m.exposure)} · in posizione in media "
        f"{num(m.avg_days_held, 1)} giorni",
        f"Commissioni {num(result.fees, 2)} {quote} "
        f"su un conto di {num(result.initial, 0)} {quote}",
    ]
    if reasons:
        lines.append("Uscite: " + ", ".join(f"{exits.get(k, k)} {v}" for k, v in reasons.items()))
    if result.rejected:
        lines.append(f"Segnali non eseguiti: {rejections(result.rejected, limit=3)}")
    lines += [
        "",
        f"Costi: commissione {pct(costs.fee, 2)}, spread {pct(costs.half_spread * 2, 2)}, "
        f"slippage {pct(costs.slippage, 2)}, stop {pct(costs.stop_slippage, 2)}.",
        "Parametri attuali sullo storico: è un controllo, non una prova out-of-sample "
        "(per quella: ksb walkforward).",
    ]
    return "\n".join(lines)
