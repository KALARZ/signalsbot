"""Signal Validator (docs/ARCHITECTURE.md §5.2): is a received signal acceptable at all?

Checks in order; the first that fails rejects the signal with its reason:

1. schema: enforced at ingestion; the stored row is rebuilt into a ``Signal``;
2. enablement: source on, strategy configured, on (the file, or /strategies) and
   accepting that source, symbol in the basket (and in the strategy's list) and
   tradeable, timeframe on;
3. freshness: not older than its source allows, not expired, not from the future;
4. duplicates: no signal with the same content (fingerprint) within one bar.
   Exact repeats are stopped at ingestion by a unique key, a second position on
   the same strategy and symbol by the Risk Manager and a unique index. Internal
   closes are exempt: see ``_duplicate``;
5. stop distance (entries): within the configured range, as a share of the price;
6. price drift (entries): since the signal, the market has moved less than a
   fraction of the distance between price and stop.

A close signal reduces risk, so it is held to the source, the strategy (which
must accept that source), freshness and duplicates only: a strategy switched off,
or a symbol taken out of the basket, can still close what it opened.

The validator sends nothing to the exchange: the caller passes the current quote.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.config.settings import Settings
from ksb.core.enums import Action, Mode
from ksb.core.signal import Signal
from ksb.core.timeutil import Clock
from ksb.db.models import SignalRecord
from ksb.execution.adapters.base import Quote
from ksb.execution.health import RulesBook
from ksb.observability import messages
from ksb.validation.strategies import strategy_enabled

HUNDRED = Decimal(100)
FUTURE_TOLERANCE = timedelta(seconds=5)
INTERNAL = "internal"  # the bot's own source: its strategies and the manual signals


@dataclass(frozen=True, slots=True)
class Verdict:
    valid: bool
    code: str = ""  # stable reason code, for grouping notifications
    detail: str = ""  # Italian, shown to the user
    retry: bool = False  # cannot be decided now (no price): look again at the next pass


ACCEPTED = Verdict(valid=True)
NO_PRICE = Verdict(valid=False, code="no_price", detail="prezzo non disponibile", retry=True)


def _reject(code: str, detail: str) -> Verdict:
    return Verdict(valid=False, code=code, detail=detail)


class SignalValidator:
    def __init__(self, *, settings: Settings, rules: RulesBook, mode: Mode, clock: Clock) -> None:
        self.settings = settings
        self.rules = rules
        self.mode = mode
        self.clock = clock

    def check(self, s: Session, record: SignalRecord, quote: Quote | None) -> Verdict:
        try:
            signal = record.to_signal()
        except ValidationError:
            return _reject("schema", "formato del segnale non valido")
        verdict = (
            self._enablement(s, signal)
            or self._freshness(signal)
            or self._duplicate(s, record, signal)
            or self._prices(signal, quote)
        )
        return verdict or ACCEPTED

    def _enablement(self, s: Session, signal: Signal) -> Verdict | None:
        source = self.settings.sources.get(signal.source)
        if source is None or not source.enabled:
            return _reject("source_disabled", f"sorgente {signal.source} non attiva")
        strategy = self.settings.strategy(signal.strategy)
        if strategy is None:
            return _reject("strategy_unknown", f"strategia {signal.strategy} non configurata")
        if signal.source not in strategy.sources:
            return _reject(
                "source_not_allowed",
                f"la strategia {signal.strategy} non accetta segnali da {signal.source}",
            )
        if signal.action is Action.CLOSE:
            return None
        if not strategy_enabled(s, self.settings, signal.strategy):
            return _reject("strategy_disabled", f"strategia {signal.strategy} disattivata")
        basket = strategy.symbols or self.settings.symbols
        if signal.symbol not in self.settings.symbols or signal.symbol not in basket:
            return _reject("symbol_not_allowed", f"{signal.symbol} non è nel paniere")
        timeframes = strategy.timeframes or self.settings.timeframes
        if signal.timeframe not in self.settings.timeframes or signal.timeframe not in timeframes:
            return _reject(
                "timeframe_not_allowed", f"timeframe {signal.timeframe.value} non abilitato"
            )
        if not self.rules.get(signal.symbol).trading:
            return _reject("symbol_not_tradeable", f"{signal.symbol} non è negoziabile ora")
        return None

    def _freshness(self, signal: Signal) -> Verdict | None:
        now = self.clock.now()
        source = self.settings.sources[signal.source]
        if signal.timestamp > now + FUTURE_TOLERANCE:
            return _reject("future", "orario del segnale nel futuro")
        age = now - signal.timestamp
        if age > timedelta(seconds=source.max_age_seconds):
            return _reject("stale", f"segnale vecchio di {int(age.total_seconds())} s")
        if signal.expires_at is not None and now >= signal.expires_at:
            return _reject("expired", "segnale scaduto")
        return None

    def _duplicate(self, s: Session, record: SignalRecord, signal: Signal) -> Verdict | None:
        """Same content received earlier, within one bar: a provider sending it again.

        Not for internal closes. Every close has the same content, and the strategy
        engine sends one only for an open position, at most once per bar (its ids
        are per bar): one sent again less than a bar later is the retry of a close
        that did not happen, and must pass. A manual close sent twice finds nothing
        left to close the second time.
        """
        if signal.source == INTERNAL and signal.action is Action.CLOSE:
            return None
        bar = timedelta(seconds=signal.timeframe.seconds)
        earlier = s.scalars(
            select(SignalRecord.id)
            .where(SignalRecord.mode == record.mode)
            .where(SignalRecord.fingerprint == record.fingerprint)
            .where(SignalRecord.id < record.id)
            .where(SignalRecord.received_at > record.received_at - bar)
            .limit(1)
        ).first()
        if earlier is not None:
            return _reject("duplicate", f"stesso segnale già ricevuto (n. {earlier})")
        return None

    def _prices(self, signal: Signal, quote: Quote | None) -> Verdict | None:
        if signal.action is not Action.BUY:
            return None  # close: no price; sell: refused by the Risk Manager (long only)
        if signal.price is None or signal.stop_loss is None:
            return _reject("schema", "prezzo o stop mancanti")
        sizing = self.settings.sizing
        distance = signal.price - signal.stop_loss
        distance_pct = distance * HUNDRED / signal.price
        if distance_pct < sizing.min_stop_distance_pct:
            return _reject(
                "stop_too_close",
                f"stop troppo vicino ({messages.num(distance_pct, 2)}%, "
                f"minimo {messages.num(sizing.min_stop_distance_pct)}%)",
            )
        if distance_pct > sizing.max_stop_distance_pct:
            return _reject(
                "stop_too_far",
                f"stop troppo lontano ({messages.num(distance_pct, 2)}%, "
                f"massimo {messages.num(sizing.max_stop_distance_pct)}%)",
            )
        if quote is None:
            return NO_PRICE
        drift = abs(quote.ask - signal.price)
        allowed = distance * sizing.max_price_drift_fraction
        if drift > allowed:
            return _reject(
                "price_drift",
                f"prezzo del segnale troppo lontano dal mercato: segnale "
                f"{messages.price(signal.price)}, mercato {messages.price(quote.ask)}; "
                f"scarto massimo {messages.price(allowed)}",
            )
        return None
