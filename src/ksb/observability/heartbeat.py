"""Heartbeats: each process writes its own row; the guardian reads the engine's."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from ksb import __version__
from ksb.db.models import Heartbeat
from ksb.observability.audit import jsonable


def beat(
    session: Session,
    component: str,
    *,
    status: str,
    started_at: datetime,
    now: datetime,
    details: dict[str, Any] | None = None,
) -> None:
    row = session.get(Heartbeat, component)
    if row is None:
        row = Heartbeat(component=component)
        session.add(row)
    row.status = status
    row.started_at = started_at
    row.last_beat_at = now
    row.pid = os.getpid()
    row.app_version = __version__
    row.details = jsonable(details or {})


def last_beat(session: Session, component: str) -> datetime | None:
    row = session.get(Heartbeat, component)
    return None if row is None else row.last_beat_at
