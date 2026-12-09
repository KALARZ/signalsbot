"""Saving a normalized signal: the first step for every source, before any check.

Every signal is saved with status ``received``, in the mode in force, whatever
its content: the Validator decides later, and the row is the start of the
audit trail. The same signal received twice (same source and ``signal_id``,
even in two simultaneous requests) is stored once: the unique ``dedup_key``
decides, and the second copy is reported as a duplicate, not as an error.

A stored signal queues the "signal received" notification in the same transaction:
the telegram process holds it a few seconds, so that the outcome usually arrives in
the same message.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ksb.core.enums import Priority
from ksb.core.signal import Signal
from ksb.core.timeutil import Clock
from ksb.db.models import SignalRecord
from ksb.db.session import Database, system_state
from ksb.observability import messages
from ksb.observability.audit import jsonable, notify


@dataclass(frozen=True, slots=True)
class Stored:
    record_id: int
    duplicate: bool


def store_signal(
    db: Database,
    signal: Signal,
    clock: Clock,
    *,
    raw_payload: Mapping[str, Any] | None = None,
) -> Stored:
    raw = None if raw_payload is None else jsonable(dict(raw_payload))
    try:
        with db.transaction() as s:
            mode = system_state(s).mode
            record = SignalRecord.from_signal(signal, mode, raw)
            record.received_at = clock.now()
            s.add(record)
            s.flush()
            record_id = record.id
            notify(
                s,
                priority=Priority.INFO,
                kind="signal",
                body=messages.signal_received(
                    mode,
                    signal.symbol,
                    signal.strategy,
                    signal.action.value,
                    signal.timeframe.value,
                    signal.source,
                ),
                now=record.received_at,
            )
    except IntegrityError:
        with db.transaction() as s:
            existing = s.scalars(
                select(SignalRecord.id).where(SignalRecord.dedup_key == signal.dedup_key)
            ).first()
        if existing is None:
            raise
        return Stored(existing, duplicate=True)
    return Stored(record_id, duplicate=False)
