"""The activity page with Download_Jobs and worker status."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import constants, render
from app.dependencies import get_db
from models.models import DownloadJob, Manga, utc_now
from services.download_manager import ACTIVE_STATES, STATE_FAILED
from services.download_progress import describe_progress
from services.worker_status import get_worker_status

router = APIRouter()

# No shared constant exists for the partial; only this page and its template use it.
ACTIVITY_JOBS = "/activity/jobs"
PAGE_TEMPLATE = "activity/index.html"
JOBS_TEMPLATE = "activity/_jobs.html"
JOBS_REFRESH_SECONDS = 5
# The HX-Trigger event the download actions send; matched by value so this page does not import that router.
JOBS_CHANGED_EVENT = "download-jobs-changed"
# Finished jobs are never deleted, so an unbounded history would make every poll heavier.
FINISHED_JOB_LIMIT = 50


def _job_rows(db: Session, active: bool) -> list[dict[str, Any]]:
    query = select(DownloadJob, Manga.title).join(Manga, Manga.id == DownloadJob.manga_id)
    if active:
        # Queue order is the order the worker runs them in.
        query = query.where(DownloadJob.state.in_(ACTIVE_STATES)).order_by(DownloadJob.created_at, DownloadJob.id)
    else:
        query = (
            query.where(DownloadJob.state.not_in(ACTIVE_STATES))
            .order_by(DownloadJob.updated_at.desc(), DownloadJob.id.desc())
            .limit(FINISHED_JOB_LIMIT)
        )
    return [
        {
            "id": job.id,
            "manga_id": job.manga_id,
            "manga_title": title,
            "scope": job.scope,
            "volume_labels": list(job.volume_labels or []),
            "state": job.state,
            "cancel_requested": bool(job.cancel_requested),
            "error_message": job.error_message,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
            "can_cancel": job.state in ACTIVE_STATES and not job.cancel_requested,
            "can_retry": job.state == STATE_FAILED,
            "progress": describe_progress(job.state, job.progress),
        }
        for job, title in db.execute(query).all()
    ]


def _context(db: Session) -> dict[str, Any]:
    active_jobs = _job_rows(db, active=True)
    return {
        "active_jobs": active_jobs,
        "finished_jobs": _job_rows(db, active=False),
        "polling": bool(active_jobs),
        "jobs_url": ACTIVITY_JOBS,
        "refresh_seconds": JOBS_REFRESH_SECONDS,
        "jobs_changed_event": JOBS_CHANGED_EVENT,
        # Read here rather than reusing the banner's cached status so a poll shows the current activity.
        "activity_worker_status": get_worker_status(db, utc_now()),
    }


@router.get(
    constants.ACTIVITY,
    summary="Activity page",
    description=(
        "Shows the download and conversion queue with each job's state and error message, so users can "
        "follow their downloads, cancel jobs they no longer want and retry failed ones. It also shows "
        "whether the background worker is online, when it last reported in and what it is doing, "
        "because queued work only progresses while the worker runs."
    ),
)
def activity_page(request: Request, db: Session = Depends(get_db)) -> Response:
    return render(request, PAGE_TEMPLATE, _context(db))


@router.get(
    ACTIVITY_JOBS,
    summary="Activity job list",
    description=(
        "Polled by the activity page while jobs are queued or running, and fetched after a cancel or "
        "retry, so the job states and the worker status stay current without reloading the page."
    ),
)
def activity_jobs(request: Request, db: Session = Depends(get_db)) -> Response:
    return render(request, JOBS_TEMPLATE, {**_context(db), "status_oob": True})
