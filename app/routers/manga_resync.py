"""Resync a manga from MangaDex."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import constants, error_response, render
from app.dependencies import current_user, get_db, get_services, is_htmx
from models.models import Manga, User, WorkerRequest, utc_now
from services.interfaces import AppServices
from services.worker_requests import ACTIVE_STATES, KIND_RESYNC, STATE_COMPLETED, STATE_RUNNING
from services.worker_status import get_worker_status

router = APIRouter()

MANGA_RESYNC = "/manga/{manga_id}/resync"
STATUS_TEMPLATE = "manga/_resync_status.html"
POLL_SECONDS = 2
# Matched by value, because the detail page imports this router for the button's address.
MANGA_CHANGED_EVENT = "manga-changed"
# htmx's status for "stop polling this element".
HTMX_STOP_POLLING = 286

MANGA_NOT_FOUND_MESSAGE = "That manga is not in the Library."
QUEUED_MESSAGE = "Resync queued."
ALREADY_QUEUED_MESSAGE = "A resync of this manga is already queued."
ALREADY_RUNNING_MESSAGE = "A resync of this manga is already running."
OFFLINE_NOTICE = "The resync starts when the background worker is back online."
# Shown when the worker finished the request without a result message.
FINISHED_MESSAGE = "The resync finished."
FAILED_MESSAGE = "The resync failed."


def _notice(reused: bool, running: bool, online: bool) -> tuple[str, str]:
    if not reused:
        message, level = QUEUED_MESSAGE, "success"
    elif running:
        message, level = ALREADY_RUNNING_MESSAGE, "info"
    else:
        message, level = ALREADY_QUEUED_MESSAGE, "info"
    if not online:
        # The request is still stored so the worker picks it up when it returns.
        return f"{message} {OFFLINE_NOTICE}", "info"
    return message, level


def _status_url(manga_id: int, request_id: int) -> str:
    return f"{MANGA_RESYNC.format(manga_id=manga_id)}?request_id={request_id}"


def _panel(
    request: Request,
    manga_id: int,
    req: WorkerRequest,
    online: bool,
    notice: Optional[str] = None,
    notice_level: str = "info",
    headers: Optional[dict[str, str]] = None,
) -> Response:
    context = {
        "request_state": req.state,
        "polling": req.state in ACTIVE_STATES,
        "status_url": _status_url(manga_id, req.id),
        "poll_seconds": POLL_SECONDS,
        "worker_online": online,
        "notice": notice,
        "notice_level": notice_level,
    }
    return render(request, STATUS_TEMPLATE, context, headers=headers)


@router.post(
    MANGA_RESYNC,
    summary="Resync a manga from MangaDex",
    description=(
        "Used by the Resync from MangaDex button on a manga's page, so users can pull fresh titles, "
        "description, tags, status, chapters and the main cover after they change on MangaDex. The background "
        "worker does the resync; the notification tells the user whether it was queued, is already queued or "
        "running, or starts once the worker is back online, and the page refreshes when it finishes."
    ),
)
def resync_manga(
    request: Request,
    manga_id: int = Path(description="Library id of the manga to resync, as shown in its page address."),
    db: Session = Depends(get_db),
    services: AppServices = Depends(get_services),
    user: Optional[User] = Depends(current_user),
) -> Response:
    if db.get(Manga, manga_id) is None:
        return error_response(request, 404, MANGA_NOT_FOUND_MESSAGE, title="Manga not found")
    worker_requests = services.worker_requests
    online = get_worker_status(db, utc_now()).online
    # Looked up first only to word the notice; create() itself does the race-free reuse.
    existing = worker_requests.find_active(KIND_RESYNC, manga_id)
    req = worker_requests.create(KIND_RESYNC, manga_id, None, user.id if user else None)
    if not is_htmx(request):
        # Without htmx there is nothing to poll; reloading the page later shows the result.
        return RedirectResponse(constants.MANGA_DETAIL.format(manga_id=manga_id), status_code=303)
    reused = existing is not None and existing.id == req.id
    message, level = _notice(reused, req.state == STATE_RUNNING, online)
    return _panel(request, manga_id, req, online, message, level)


@router.get(
    MANGA_RESYNC,
    summary="Progress of a resync",
    description=(
        "Used by a manga's page while the background worker resyncs the manga from MangaDex, so the user sees "
        "whether the resync is waiting or running, gets its result as a notification, and the page shows the "
        "refreshed metadata, volumes and cover without a reload."
    ),
)
def resync_status(
    request: Request,
    manga_id: int = Path(description="Library id of the manga whose resync the page waits for."),
    request_id: int = Query(
        description="The resync request the page waits for, as returned by the Resync from MangaDex button."
    ),
    db: Session = Depends(get_db),
) -> Response:
    req = db.get(WorkerRequest, request_id)
    if req is None or req.kind != KIND_RESYNC or req.scope != str(manga_id):
        # Nothing to wait for: the panel empties and its polling stops.
        return Response(status_code=HTMX_STOP_POLLING)
    online = get_worker_status(db, utc_now()).online
    if req.state in ACTIVE_STATES:
        return _panel(request, manga_id, req, online)
    completed = req.state == STATE_COMPLETED
    message = req.result_message or (FINISHED_MESSAGE if completed else FAILED_MESSAGE)
    return _panel(
        request,
        manga_id,
        req,
        online,
        message,
        "success" if completed else "error",
        headers={"HX-Trigger": MANGA_CHANGED_EVENT},
    )
