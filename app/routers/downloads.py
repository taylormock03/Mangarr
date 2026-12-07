"""Download_Job enqueue, cancel and retry actions."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import constants, error_response, render
from app.dependencies import get_db, get_services, is_htmx
from app.validators import ValidationError
from models.models import DownloadJob, Manga
from services.download_manager import SCOPE_ALL, SCOPE_CONVERT, SCOPE_MISSING, SCOPE_ONE, SCOPES, STATE_FAILED
from services.errors import ConflictError, NotFoundError
from services.interfaces import AppServices
from services.worker_status import get_worker_status

router = APIRouter()

NOTIFICATION_TEMPLATE = "partials/notification.html"
# Sent as HX-Trigger whenever a job row changes, so a job list on the page can refresh itself.
JOBS_CHANGED_EVENT = "download-jobs-changed"
VOLUME_LABEL_MAX = 50

DOWNLOAD_OFFLINE_NOTICE = "It starts when the background worker is back online."
CANCEL_OFFLINE_NOTICE = "The background worker is offline, so the download stops when it is back online."
MANGA_NOT_FOUND_MESSAGE = "That manga is not in the Library."
VOLUME_NOT_FOUND_MESSAGE = "That volume is not part of this manga."
JOB_NOT_FOUND_MESSAGE = "That download no longer exists."
CANCEL_FINISHED_MESSAGE = "That download has already finished, so it cannot be cancelled."
RETRY_NOT_FAILED_MESSAGE = "Only a failed download can be retried."
RETRY_VOLUMES_BUSY_MESSAGE = "Every volume of that download is already queued in another download."
INVALID_SCOPE_MESSAGE = "Choose what to download: one volume, the missing volumes, every volume or a conversion."
MISSING_LABEL_MESSAGE = f"Choose a volume to download, using at most {VOLUME_LABEL_MAX} characters."

# Worded per scope because enqueue returns None both for "already queued" and "nothing to do".
_NOTHING_QUEUED = {
    SCOPE_ONE: "Volume {label} of {title} is already queued or downloading.",
    SCOPE_MISSING: "{title} has no missing volumes left to queue.",
    SCOPE_ALL: "Every volume of {title} is already queued or downloading.",
    SCOPE_CONVERT: "{title} has no files left to convert to its target format.",
}
_QUEUED = {
    SCOPE_ONE: "Download queued for volume {label} of {title}.",
    SCOPE_MISSING: "Download queued for the missing volumes of {title}.",
    SCOPE_ALL: "Download queued for every volume of {title}.",
    SCOPE_CONVERT: "Conversion queued for {title}.",
}


def _worker_online(db: Session) -> bool:
    return get_worker_status(db, datetime.utcnow()).online


def _notify(request: Request, message: str, level: str, redirect_to: str, changed: bool) -> Response:
    if not is_htmx(request):
        # Without htmx there is no notification area to fill; the page's worker banner still shows an offline worker.
        return RedirectResponse(redirect_to, status_code=303)
    # Out of band, so the triggering element can use any swap (normally hx-swap="none").
    headers = {"HX-Trigger": JOBS_CHANGED_EVENT} if changed else None
    return render(request, NOTIFICATION_TEMPLATE, {"message": message, "level": level, "oob": True}, headers=headers)


def _validate_scope(raw: str) -> str:
    scope = raw.strip().lower()
    if scope not in SCOPES:
        raise ValidationError("scope", INVALID_SCOPE_MESSAGE)
    return scope


def _validate_volume_label(raw: Optional[str]) -> str:
    label = (raw or "").strip()
    if not label or len(label) > VOLUME_LABEL_MAX:
        raise ValidationError("volume_label", MISSING_LABEL_MESSAGE)
    return label


@router.post(
    constants.DOWNLOAD_ENQUEUE,
    summary="Queue a download or conversion for a manga",
    description=(
        "Used by the download and convert buttons on a manga's page, so users can fetch one volume, the "
        "volumes not downloaded yet, every volume, or convert downloaded files to the manga's target format "
        "without filesystem access. The background worker runs the job; the request is accepted while the "
        "worker is offline, and the notification says whether a job was queued or every volume asked for is "
        "already queued."
    ),
)
async def enqueue_download(
    request: Request,
    manga_id: int = Path(description="Library id of the manga to download, as shown in its page address."),
    # Defaulted so a missing field gets the app's own 422 message instead of FastAPI's JSON.
    scope: str = Form(
        "",
        description=(
            "What to queue: \"one\" for a single volume, \"missing\" for the volumes not downloaded yet, "
            "\"all\" for every volume, or \"convert\" to convert downloaded files to the target format."
        )
    ),
    volume_label: Optional[str] = Form(
        None,
        description="Label of the volume to download, as shown on the manga's page. Used only with \"one\".",
    ),
    db: Session = Depends(get_db),
    services: AppServices = Depends(get_services),
) -> Response:
    scope = _validate_scope(scope)
    label = _validate_volume_label(volume_label) if scope == SCOPE_ONE else None
    manga = db.get(Manga, manga_id)
    if manga is None:
        return error_response(request, 404, MANGA_NOT_FOUND_MESSAGE, title="Manga not found")
    title = manga.title
    try:
        job_id = await services.download_queue.enqueue(manga_id, scope, label)
    except NotFoundError:
        # The manga was checked above, so this is the volume, unless the manga was deleted meanwhile.
        message = VOLUME_NOT_FOUND_MESSAGE if db.get(Manga, manga_id) is not None else MANGA_NOT_FOUND_MESSAGE
        return error_response(request, 404, message, title="Not found")
    redirect_to = constants.MANGA_DETAIL.format(manga_id=manga_id)
    if job_id is None:
        return _notify(request, _NOTHING_QUEUED[scope].format(label=label, title=title), "info", redirect_to, False)
    message = _QUEUED[scope].format(label=label, title=title)
    if not _worker_online(db):
        # The job is stored either way; the worker picks it up when it returns.
        return _notify(request, f"{message} {DOWNLOAD_OFFLINE_NOTICE}", "info", redirect_to, True)
    return _notify(request, message, "success", redirect_to, True)


@router.post(
    constants.DOWNLOAD_CANCEL,
    summary="Cancel a download",
    description=(
        "Used by the cancel button on the activity page, so users can drop a queued download or stop one "
        "that is running. A queued download is cancelled at once; a running one is stopped by the background "
        "worker, which keeps the volumes it already finished. The request is accepted while the worker is "
        "offline."
    ),
)
async def cancel_download(
    request: Request,
    job_id: int = Path(description="Id of the download to cancel, as listed on the activity page."),
    db: Session = Depends(get_db),
    services: AppServices = Depends(get_services),
) -> Response:
    try:
        outcome = await services.download_queue.cancel(job_id)
    except NotFoundError:
        return error_response(request, 404, JOB_NOT_FOUND_MESSAGE, title="Download not found")
    except ConflictError:
        return error_response(request, 409, CANCEL_FINISHED_MESSAGE, title="Download finished")
    if outcome == "cancelled":
        return _notify(request, "Download cancelled.", "success", constants.ACTIVITY, True)
    if not _worker_online(db):
        return _notify(request, f"Cancel requested. {CANCEL_OFFLINE_NOTICE}", "info", constants.ACTIVITY, True)
    return _notify(request, "Cancel requested. The download stops shortly.", "success", constants.ACTIVITY, True)


@router.post(
    constants.DOWNLOAD_RETRY,
    summary="Retry a failed download",
    description=(
        "Used by the retry button on the activity page, so users can queue a failed download again after "
        "fixing its cause, without asking for every volume again. The request is accepted while the "
        "background worker is offline."
    ),
)
async def retry_download(
    request: Request,
    job_id: int = Path(description="Id of the failed download to retry, as listed on the activity page."),
    db: Session = Depends(get_db),
    services: AppServices = Depends(get_services),
) -> Response:
    try:
        await services.download_queue.retry(job_id)
    except NotFoundError:
        return error_response(request, 404, JOB_NOT_FOUND_MESSAGE, title="Download not found")
    except ConflictError:
        # Read only to word the refusal; the retry itself was the race-free check.
        job = db.get(DownloadJob, job_id)
        still_failed = job is not None and job.state == STATE_FAILED
        message = RETRY_VOLUMES_BUSY_MESSAGE if still_failed else RETRY_NOT_FAILED_MESSAGE
        return error_response(request, 409, message, title="Download not retried")
    message = "Download queued again."
    if not _worker_online(db):
        return _notify(request, f"{message} {DOWNLOAD_OFFLINE_NOTICE}", "info", constants.ACTIVITY, True)
    return _notify(request, message, "success", constants.ACTIVITY, True)
