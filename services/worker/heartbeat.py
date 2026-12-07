"""Worker_Heartbeat: the singleton row the Web_App reads to tell whether the Background_Worker is alive."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from models.models import WorkerHeartbeat
from services.database_utils import run_write
from services.errors import DatabaseBusyError

log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = timedelta(seconds=10)
ACTIVITY_IDLE = "idle"


def _naive_utc(value: datetime) -> datetime:
    # Stored times are naive UTC, which is what the Web_App compares against.
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


class Heartbeat:
    """Writes the Worker_Heartbeat row at most once per heartbeat interval."""

    def __init__(
        self,
        session_factory: Optional[sessionmaker] = None,
        started_at: Optional[datetime] = None,
        interval: timedelta = HEARTBEAT_INTERVAL,
    ) -> None:
        self._session_factory = session_factory
        self._started_at = _naive_utc(started_at) if started_at is not None else None
        self._interval = interval
        self._last_touch: Optional[datetime] = None

    def is_due(self, now: datetime, within: timedelta = timedelta(0)) -> bool:
        """Whether the interval has passed, or will have passed before a check ``within`` from now."""
        if self._last_touch is None:
            return True
        elapsed = _naive_utc(now) - self._last_touch
        # A clock stepped backwards must not freeze the heartbeat until it catches up.
        return elapsed < timedelta(0) or elapsed >= self._interval or elapsed + within > self._interval

    def touch_if_due(self, now: datetime, activity: Optional[str] = None, within: timedelta = timedelta(0)) -> bool:
        """Write the heartbeat when ``is_due``; return whether a write happened."""
        if not self.is_due(now, within):
            return False
        return self.touch(now, activity)

    def touch(self, now: datetime, activity: Optional[str] = None) -> bool:
        now = _naive_utc(now)
        if self._started_at is None:
            self._started_at = now
        values = {
            "last_seen_at": now,
            "worker_pid": os.getpid(),
            "worker_started_at": self._started_at,
            "current_activity": activity or ACTIVITY_IDLE,
        }

        def write(session: Session) -> None:
            # Upsert so the first write after a fresh database creates the singleton row.
            statement = sqlite_insert(WorkerHeartbeat).values(id=1, **values)
            session.execute(statement.on_conflict_do_update(index_elements=["id"], set_=values))

        try:
            run_write(write, self._session_factory)
        except DatabaseBusyError:
            # A missed beat is retried on the next poll; stopping the worker over it would be worse.
            log.warning("could not update the worker heartbeat: the database is busy")
            return False
        self._last_touch = now
        return True


_default: Optional[Heartbeat] = None


def _default_heartbeat() -> Heartbeat:
    global _default
    if _default is None:
        _default = Heartbeat()
    return _default


def touch_if_due(now: datetime, activity: Optional[str] = None) -> bool:
    """Update the process-wide heartbeat through the default session factory when it is due."""
    return _default_heartbeat().touch_if_due(now, activity)


def reset() -> None:
    """Forget the process-wide heartbeat state; tests and a restarted worker start a fresh beat."""
    global _default
    _default = None
