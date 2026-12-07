"""One Background_Worker poll iteration, kept apart from the runner so tests can drive it a step at a time."""
from __future__ import annotations

import inspect
import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from sqlalchemy.orm import sessionmaker

from services import worker_requests
from services.errors import DatabaseBusyError
from services.worker import registry
from services.worker.heartbeat import Heartbeat

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 3
REQUEST_RETENTION_DAYS = 7
CLEANUP_INTERVAL = timedelta(days=1)

# Shown on the activity page while an Update_Checker run is in progress.
ACTIVITY_UPDATE_CHECK = "Checking for new chapters"

NO_HANDLER_MESSAGE = "The worker cannot process this kind of request."
REQUEST_FAILED_MESSAGE = "The request did not finish. The worker log has the details."


async def call(fn: Callable[..., Any], *args: Any) -> Any:
    """Call a registered handler or hook, awaiting it when it is async."""
    result = fn(*args)
    if inspect.isawaitable(result):
        result = await result
    return result


def _name(fn: Any) -> str:
    return getattr(fn, "__qualname__", None) or repr(fn)


class Poller:
    """Runs one poll iteration against the registrations in ``services.worker.registry``."""

    def __init__(
        self,
        ctx: Any,
        session_factory: Optional[sessionmaker] = None,
        heartbeat: Optional[Heartbeat] = None,
    ) -> None:
        self._ctx = ctx
        self._session_factory = session_factory
        self._heartbeat = heartbeat or Heartbeat(session_factory)
        self._last_cleanup: Optional[datetime] = None

    @property
    def heartbeat(self) -> Heartbeat:
        return self._heartbeat

    @property
    def last_cleanup(self) -> Optional[datetime]:
        return self._last_cleanup

    async def step(self, now: datetime) -> None:
        """Run one poll iteration; a failing part is logged and the rest still runs."""
        # The next check is the next poll, so a beat that would be overdue by then is written now.
        self.touch_heartbeat(now, timedelta(seconds=POLL_INTERVAL_SECONDS))
        await self._run_poll_hooks(now)
        job_handler = registry.get_job_handler()
        await self._check_cancel(job_handler, now)
        await self._start_next_job(job_handler, now)
        await self._process_next_request(now)
        self._cleanup_if_due(now)

    def touch_heartbeat(self, now: datetime, next_check_in: timedelta = timedelta(0)) -> bool:
        """Write the Worker_Heartbeat when it is due now or would be overdue at the next check, which
        comes ``next_check_in`` from now; return whether a write happened."""
        try:
            # Checked first so the activity lookup only runs when a write will follow.
            if not self._heartbeat.is_due(now, next_check_in):
                return False
            return self._heartbeat.touch(now, self.current_activity())
        except Exception:
            logger.exception("Could not update the worker heartbeat")
            return False

    def current_activity(self) -> Optional[str]:
        """Describe what the worker is doing; None means idle."""
        handler = registry.get_job_handler()
        if handler is not None and handler.is_running():
            activity = handler.current_activity()
            if activity:
                return activity
        # Compared with True so a scheduler without the property (or a method of that name) reads as idle.
        if getattr(self._ctx.scheduler, "is_running", False) is True:
            return ACTIVITY_UPDATE_CHECK
        return None

    async def _run_poll_hooks(self, now: datetime) -> None:
        for hook in registry.poll_hooks():
            try:
                await call(hook, self._ctx, now)
            except Exception:
                logger.exception("Poll hook %s failed", _name(hook))

    async def _check_cancel(self, handler: Any, now: datetime) -> None:
        if handler is None:
            return
        try:
            await call(handler.check_cancel, self._ctx, now)
        except Exception:
            logger.exception("The download job cancel check failed")

    async def _start_next_job(self, handler: Any, now: datetime) -> None:
        try:
            if handler is not None and handler.is_running():
                return
        except Exception:
            logger.exception("Could not tell whether a download job is running")
            return
        for hook in registry.before_next_job_hooks():
            try:
                await call(hook, self._ctx)
            except Exception:
                # Holding back every download over one broken hook would be worse than starting the job.
                logger.exception("Before-next-job hook %s failed", _name(hook))
        if handler is None:
            return
        try:
            await call(handler.start_next, self._ctx, now)
        except Exception:
            logger.exception("Could not start the next download job")

    async def _process_next_request(self, now: datetime) -> None:
        try:
            req = worker_requests.claim_next(now, session_factory=self._session_factory)
        except DatabaseBusyError:
            logger.warning("Could not claim the next worker request: the database is busy")
            return
        except Exception:
            logger.exception("Could not claim the next worker request")
            return
        if req is None:
            return
        handler = registry.get_request_handler(req.kind)
        if handler is None:
            logger.error("No handler is registered for worker request %s of kind %r", req.id, req.kind)
            self._fail(req, NO_HANDLER_MESSAGE)
            return
        try:
            # Handlers finish their own requests, because some finish later or leave the request running on purpose.
            await call(handler, req, self._ctx)
        except Exception:
            logger.exception("Worker request %s of kind %r failed", req.id, req.kind)
            self._fail(req, REQUEST_FAILED_MESSAGE)

    def _fail(self, req: Any, message: str) -> None:
        try:
            worker_requests.finish(
                req,
                worker_requests.STATE_FAILED,
                message,
                now=self._clock_now(),
                session_factory=self._session_factory,
            )
        except Exception:
            # The request stays running, and startup recovery returns it to pending on the next start.
            logger.exception("Could not record the failure of worker request %s", req.id)

    def _cleanup_if_due(self, now: datetime) -> None:
        last = self._last_cleanup
        # A clock stepped backwards counts as due, so cleanup cannot stall until it catches up.
        if last is not None and timedelta(0) <= now - last < CLEANUP_INTERVAL:
            return
        try:
            deleted = worker_requests.cleanup_older_than(
                REQUEST_RETENTION_DAYS, now=now, session_factory=self._session_factory
            )
        except DatabaseBusyError:
            # Left due, so the next poll tries again.
            logger.warning("Could not clean up old worker requests: the database is busy")
            return
        except Exception:
            # Retried tomorrow instead of on every poll, so a lasting fault does not flood the log.
            logger.exception("Could not clean up old worker requests")
            self._last_cleanup = now
            return
        self._last_cleanup = now
        if deleted:
            logger.info("Deleted %d finished worker request(s) older than %d days", deleted, REQUEST_RETENTION_DAYS)

    def _clock_now(self) -> Optional[datetime]:
        clock = getattr(self._ctx, "clock", None)
        return clock.now() if clock is not None else None
