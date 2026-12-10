"""Download_Job handler: runs one claimed job at a time and stops it when the worker stops."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from models.models import DownloadJob, Manga, utc_now
from services.database_utils import session_scope
from services.download_manager import STATE_CONVERTING, STATE_FAILED
from services.errors import DatabaseBusyError, DownloadError
from services.worker import registry

logger = logging.getLogger(__name__)

JOB_FAILED_MESSAGE = "The download job stopped unexpectedly. The worker log has the details."
# Matches the length of WorkerHeartbeat.current_activity.
ACTIVITY_MAX_LENGTH = 100


def _now(ctx: Any) -> datetime:
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else utc_now()


class DownloadJobHandler:
    """Claims the next queued Download_Job when none runs and runs it as a background task."""

    def __init__(self, session_factory: Optional[sessionmaker] = None) -> None:
        self._session_factory = session_factory
        self._task: Optional[asyncio.Task[Any]] = None
        self._job_id: Optional[int] = None
        self._ctx: Any = None

    @property
    def current_job_id(self) -> Optional[int]:
        return self._job_id if self.is_running() else None

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start_next(self, ctx: Any, now: Optional[datetime] = None) -> Optional[int]:
        """Claim the oldest queued job and start it; return its id, or None when nothing started."""
        if self.is_running():
            return None
        try:
            job = ctx.download_manager.claim_next_job(now or _now(ctx))
        except DatabaseBusyError:
            # The next poll claims again, so a busy database only delays the start.
            logger.warning("Could not claim the next download job: the database is busy")
            return None
        if job is None:
            return None
        self._ctx = ctx
        self._job_id = job.id
        # Run in the background so the poll loop keeps the heartbeat and cancel checks going.
        self._task = asyncio.get_running_loop().create_task(self._run(job, ctx))
        self._task.add_done_callback(self._run_done)
        return job.id

    def check_cancel(self, ctx: Any = None, now: Optional[datetime] = None) -> bool:
        """Stop the running job's subprocess when a cancel was requested for it."""
        if not self.is_running():
            return False
        return (ctx or self._ctx).download_manager.check_cancel()

    def current_activity(self) -> Optional[str]:
        """Describe the running job for the Worker_Heartbeat; None when no job runs."""
        job_id = self.current_job_id
        if job_id is None:
            return None
        fallback = f"Running download job {job_id}"
        try:
            with session_scope(self._session_factory) as session:
                row = session.execute(
                    select(DownloadJob.state, Manga.custom_title, Manga.title)
                    .join(Manga, Manga.id == DownloadJob.manga_id)
                    .where(DownloadJob.id == job_id)
                ).first()
        except SQLAlchemyError:
            # The heartbeat must still be written, so a failed lookup only loses the detail.
            logger.warning("Could not read download job %s for the worker activity", job_id)
            return fallback
        if row is None:
            return fallback
        state, custom_title, title = row
        verb = "Converting" if state == STATE_CONVERTING else "Downloading"
        return f"{verb} {custom_title or title}"[:ACTIVITY_MAX_LENGTH]

    def recover(self, ctx: Any) -> int:
        """Startup hook: put jobs a stopped worker left running back in the queue."""
        count = ctx.download_manager.recover_on_startup()
        if count:
            logger.info("Returned %d interrupted download job(s) to the queue", count)
        return count

    def stop(self, ctx: Any = None) -> None:
        """Shutdown hook: stop the running subprocess and return the job to the queue."""
        if not self.is_running():
            return
        ctx = self._ctx or ctx
        ctx.downloader.terminate()
        # The Converter has no terminate(); cancelling the task makes it kill Calibre.
        self._task.cancel()
        # The task requeues the job itself once it sees the cancel, but the loop may stop first.
        ctx.download_manager.recover_on_startup()
        logger.info("Stopped download job %s; it runs again after the next start", self._job_id)

    async def _run(self, job: DownloadJob, ctx: Any) -> Optional[str]:
        manager = ctx.download_manager
        try:
            return await manager.run_job(job, ctx)
        except DownloadError as exc:
            logger.warning("Download job %s failed: %s", job.id, exc)
            # run_job records its own failures; this covers one that escaped it.
            return manager._finish(job, STATE_FAILED, ctx, str(exc) or JOB_FAILED_MESSAGE)
        except Exception:
            logger.exception("Download job %s failed", job.id)
            return manager._finish(job, STATE_FAILED, ctx, JOB_FAILED_MESSAGE)

    def _run_done(self, task: asyncio.Task[Any]) -> None:
        if task is self._task:
            self._task = None
            self._job_id = None
        if not task.cancelled() and task.exception() is not None:
            # Recording the failure itself failed; startup recovery requeues the job on the next start.
            logger.error("Could not record the download job result", exc_info=task.exception())


handler = DownloadJobHandler()
registry.set_job_handler(handler)
registry.register_startup_recovery(handler.recover)
registry.register_shutdown_hook(handler.stop)
