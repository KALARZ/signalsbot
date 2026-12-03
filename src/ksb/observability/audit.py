"""Audit trail (``events``) and the notification outbox (``notifications``).

Both are written inside the caller's transaction, so a state change and its
record are committed together or not at all.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ksb.core.enums import Mode, NotificationStatus, Priority
from ksb.db.models import Event, Notification

THROTTLE_WINDOW = timedelta(minutes=10)


def record_event(
    session: Session,
    *,
    actor: str,
    event_type: str,
    mode: Mode | None = None,
    entity_type: str | None = None,
    entity_id: str | int | None = None,
    data: dict[str, Any] | None = None,
    ts: datetime | None = None,
) -> None:
    """Append one state change to the audit log."""
    event = Event(
        actor=actor,
        event_type=event_type,
        mode=mode,
        entity_type=entity_type,
        entity_id=None if entity_id is None else str(entity_id),
        data=_jsonable(data or {}),
    )
    if ts is not None:
        event.ts = ts
    session.add(event)


def notify(
    session: Session,
    *,
    priority: Priority,
    kind: str,
    body: str,
    now: datetime,
    throttle_key: str | None = None,
) -> bool:
    """Queue a Telegram message. With ``throttle_key``, repeats within 10 minutes are dropped.

    Returns False when the message was throttled.
    """
    if throttle_key is not None:
        recent = session.scalars(
            select(Notification.id)
            .where(Notification.throttle_key == throttle_key)
            .where(Notification.created_at >= now - THROTTLE_WINDOW)
            .limit(1)
        ).first()
        if recent is not None:
            return False
    session.add(
        Notification(
            priority=priority,
            kind=kind,
            body=body,
            status=NotificationStatus.PENDING,
            throttle_key=throttle_key,
            created_at=now,
        )
    )
    return True


def _jsonable(value: Any) -> Any:
    """Convert decimals, datetimes and enums to strings so the payload fits a JSON column."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(v) for v in value]
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
