"""APScheduler wrapper that runs the Update_Checker on the Check_Interval (Background_Worker only)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy.orm import Session, sessionmaker

from models.models import ScheduledTask
from services import scheduled_tasks
from services.database_utils import run_write
from services.errors import ConflictError

logger = logging.getLogger(__name__)

JOB_ID = "update_checker"
TASK_TYPE = scheduled_tasks.UPDATE_CHECK_TASK_TYPE
CHECK_ALREADY_RUNNING_MESSAGE = "A check is already running. Try again when it finishes."
CHECK_FINISHED_MESSAGE = "The check finished."


class CheckAlreadyRunningError(ConflictError):
    """run_now was called while another Update_Checker run is in progress."""

    def __init__(self, message: str = CHECK_ALREADY_RUNNING_MESSAGE):
        super().__init__(message)


class _UtcClock:
    def now(self) -> datetime:
        # Naive UTC, matching the naive DateTime columns the models store.
        return datetime.now(timezone.utc).replace(tzinfo=None)


def _get_or_create_task(session: Session) -> ScheduledTask:
    task = (
        session.query(ScheduledTask)
        .filter(ScheduledTask.task_type == TASK_TYPE)
        .order_by(ScheduledTask.id)
        .first()
    )
    if task is None:
        task = ScheduledTask(task_type=TASK_TYPE, enabled=True, failure_count=0)
        session.add(task)
        session.flush()
    return task


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def run_summary_message(summary: Any) -> str:
    """Describe a Library run for the run history; tolerates checkers that return no summary."""
    checked = getattr(summary, "checked", None)
    if checked is None:
        return CHECK_FINISHED_MESSAGE
    failed = len(getattr(summary, "failed", None) or [])
    new_volumes = getattr(summary, "new_volumes", 0) or 0
    queued = getattr(summary, "queued", 0) or 0
    return (
        f"Checked {checked} manga, {failed} failed, "
        f"{_plural(new_volumes, 'new volume', 'new volumes')}, {queued} queued."
    )


class Scheduler:
    """Owns the single AsyncIOScheduler and the ScheduledTask run tracking."""

    def __init__(
        self,
        update_checker: Any,
        session_factory: Optional[sessionmaker] = None,
        clock: Any = None,
    ) -> None:
        self._update_checker = update_checker
        self._session_factory = session_factory
        self._clock = clock or _UtcClock()
        self._scheduler = AsyncIOScheduler(timezone=timezone.utc)
        self._interval_hours: Optional[int] = None
        # Next scheduled run in the injected clock's time, so a fake clock gives exact values.
        self._next_run_at: Optional[datetime] = None
        self._running = False

    @property
    def next_run_at(self) -> Optional[datetime]:
        return self._next_run_at

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self, interval_hours: int) -> None:
        """Register the Update_Checker job and start the scheduler; needs a running event loop."""
        next_run_at = self._plan(interval_hours)
        self._scheduler.add_job(
            self.run_scheduled,
            trigger=IntervalTrigger(hours=interval_hours, timezone=timezone.utc),
            id=JOB_ID,
            name="Update_Checker",
            replace_existing=True,
            next_run_time=self._to_scheduler_time(next_run_at),
            max_instances=1,
            coalesce=True,
            # A busy worker loop can wake late; the check should still run instead of being dropped.
            misfire_grace_time=None,
        )
        self._scheduler.start()

    def reschedule(self, hours: int) -> None:
        """Move the Update_Checker to a new interval, counted from the last run."""
        next_run_at = self._plan(hours)
        if self._scheduler.get_job(JOB_ID) is None:
            return
        self._scheduler.modify_job(
            JOB_ID,
            trigger=IntervalTrigger(hours=hours, timezone=timezone.utc),
            next_run_time=self._to_scheduler_time(next_run_at),
        )
        logger.info("Update_Checker rescheduled to every %s hours, next run at %s", hours, next_run_at)

    async def run_now(self, scope: Optional[int] = None) -> None:
        """Run the Update_Checker for one manga or the whole Library; re-raises an aborted run.

        Raises CheckAlreadyRunningError, without running, while another run is in progress.
        """
        await self._run(scope, scheduled_tasks.TRIGGER_MANUAL)

    async def run_scheduled(self) -> None:
        """The interval job: a full Library run whose abort is logged and counted, not raised."""
        try:
            await self._run(None, scheduled_tasks.TRIGGER_SCHEDULED)
        except Exception:
            # Already logged (and an abort counted); raising would only make APScheduler log it again.
            pass

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    async def _run(self, scope: Optional[int], trigger: str) -> None:
        # max_instances only guards the interval job, so check-now runs need this guard too.
        if self._running:
            logger.info("Update_Checker run skipped for scope %s: a run is in progress", "library" if scope is None else scope)
            raise CheckAlreadyRunningError()
        self._running = True
        self._mark_running()
        # Only Library runs are the scheduled task; a one-manga check is not part of its history.
        task_run_id = self._start_task_run(trigger) if scope is None else None
        try:
            summary = await self._update_checker.run(scope)
        except Exception as exc:
            logger.error("Update_Checker run aborted: %s", exc, exc_info=True)
            self._finish_task_run(task_run_id, scheduled_tasks.OUTCOME_FAILED, str(exc) or type(exc).__name__)
            self._record_run_end(succeeded=False)
            raise
        else:
            self._finish_task_run(task_run_id, scheduled_tasks.OUTCOME_SUCCEEDED, run_summary_message(summary))
            self._record_run_end(succeeded=True)
        finally:
            self._running = False

    def _plan(self, interval_hours: int) -> datetime:
        """Work out and store the next run time for ``interval_hours`` since the last run."""
        self._interval_hours = interval_hours
        interval = timedelta(hours=interval_hours)
        now = self._clock.now()

        running = self._running

        def write(session: Session) -> datetime:
            task = _get_or_create_task(session)
            if not running:
                # A mark left by a worker that stopped mid-run would otherwise claim a check is still running.
                task.running_since = None
            if task.last_run_at is None:
                next_run_at = now + interval
            else:
                # An overdue check (e.g. the worker was down) runs straight away.
                next_run_at = max(task.last_run_at + interval, now)
            task.next_run_at = next_run_at
            return next_run_at

        self._next_run_at = run_write(write, self._session_factory)
        return self._next_run_at

    def _record_run_end(self, succeeded: bool) -> None:
        finished_at = self._clock.now()
        self._advance_next_run(finished_at)
        next_run_at = self._next_run_at

        def write(session: Session) -> None:
            task = _get_or_create_task(session)
            task.last_run_at = finished_at
            task.next_run_at = next_run_at
            task.running_since = None
            task.failure_count = 0 if succeeded else (task.failure_count or 0) + 1

        run_write(write, self._session_factory)

    def _mark_running(self) -> None:
        started_at = self._clock.now()

        def write(session: Session) -> None:
            _get_or_create_task(session).running_since = started_at

        try:
            run_write(write, self._session_factory)
        except Exception:
            # The mark only lets the Web_App warn about overlapping checks, so the run goes ahead without it.
            logger.warning("Could not record the start of the Update_Checker run", exc_info=True)

    def _start_task_run(self, trigger: str) -> Optional[int]:
        try:
            return scheduled_tasks.start_run(
                scheduled_tasks.TASK_UPDATE_CHECK, trigger, self._clock.now(), self._session_factory
            )
        except Exception:
            # The history only informs the tasks page, so the check goes ahead without it.
            logger.warning("Could not record the start of the update check in the run history", exc_info=True)
            return None

    def _finish_task_run(self, run_id: Optional[int], outcome: str, message: str) -> None:
        if run_id is None:
            return
        try:
            scheduled_tasks.finish_run(run_id, outcome, self._clock.now(), message, self._session_factory)
        except Exception:
            # Left running in the history; the next worker start marks it interrupted.
            logger.warning("Could not record the end of the update check in the run history", exc_info=True)

    def _advance_next_run(self, now: datetime) -> None:
        # Mirrors APScheduler: each fire moves on by one interval, and coalesced or skipped fires collapse.
        if self._next_run_at is None or self._interval_hours is None:
            return
        interval = timedelta(hours=self._interval_hours)
        while self._next_run_at <= now:
            self._next_run_at += interval

    def _to_scheduler_time(self, value: datetime) -> datetime:
        # Keep the delay from the injected clock so a fake clock never makes APScheduler fire early.
        return datetime.now(timezone.utc) + (value - self._clock.now())
