"""Background_Worker online/offline status derived from the Worker_Heartbeat row."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from models.models import WorkerHeartbeat
from services.interfaces import WorkerStatus

WORKER_OFFLINE_THRESHOLD = timedelta(seconds=60)


def _naive_utc(value: datetime) -> datetime:
    # Heartbeat times are stored as naive UTC; an aware clock value would not compare with them.
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def get_worker_status(session: Session, now: datetime) -> WorkerStatus:
    """Report the worker online while its heartbeat is at most 60 seconds old."""
    heartbeat = session.get(WorkerHeartbeat, 1)
    if heartbeat is None or heartbeat.last_seen_at is None:
        return WorkerStatus(online=False, last_seen_at=None, current_activity=None)
    last_seen_at = heartbeat.last_seen_at
    online = _naive_utc(now) - last_seen_at <= WORKER_OFFLINE_THRESHOLD
    # A stale activity would claim work that an offline worker is not doing.
    activity = heartbeat.current_activity if online else None
    return WorkerStatus(online=online, last_seen_at=last_seen_at, current_activity=activity)
