"""Check-now actions for the whole Library or one manga."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import constants, render
from app.dependencies import current_user, get_db, get_services, is_htmx
from models.models import Manga, ScheduledTask, User
from services.interfaces import AppServices
from services.worker_requests import KIND_CHECK_NOW, STATE_RUNNING
from services.worker_status import get_worker_status

router = APIRouter()

BUTTON_TEMPLATE = "checks/check_now_button.html"
OFFLINE_NOTICE = "The check starts when the background worker is back online."
MANGA_NOT_FOUND_MESSAGE = "That manga is not in the Library."
# Same text as the Scheduler's refusal, which a request created in a race ends up failed with.
CHECK_RUNNING_MESSAGE = "A check is already running. Try again when it finishes."


def _notice(subject: str, reused: bool, running: bool, online: bool) -> tuple[str, str]:
    if not reused:
        message, level = f"Check queued for {subject}.", "success"
    elif running:
        message, level = f"A check is already running for {subject}.", "warning"
    else:
        message, level = f"A check is already queued for {subject}.", "info"
    if not online:
        # The request is still stored so the worker picks it up when it returns.
        return f"{message} {OFFLINE_NOTICE}", "info"
    return message, level


def _check_running(db: Session) -> bool:
    # The Scheduler marks its task row for the length of every run, scheduled or check-now.
    query = select(ScheduledTask.id).where(ScheduledTask.running_since.is_not(None)).limit(1)
    return db.scalar(query) is not None


def _request_check(
    request: Request,
    db: Session,
    services: AppServices,
    user: Optional[User],
    manga_id: Optional[int],
    subject: str,
    redirect_to: str,
) -> Response:
    worker_requests = services.worker_requests
    online = get_worker_status(db, datetime.utcnow()).online
    # Looked up first only to word the notice; create() itself does the race-free reuse.
    existing = worker_requests.find_active(KIND_CHECK_NOW, manga_id)
    if existing is not None and existing.state == STATE_RUNNING:
        message, level = _notice(subject, True, True, online)
    elif online and _check_running(db):
        # The worker runs one check at a time and would refuse this one, so nothing is queued.
        message, level = CHECK_RUNNING_MESSAGE, "warning"
    else:
        req = worker_requests.create(KIND_CHECK_NOW, manga_id, None, user.id if user else None)
        reused = existing is not None and existing.id == req.id
        message, level = _notice(subject, reused, req.state == STATE_RUNNING, online)
    if not is_htmx(request):
        # Without htmx there is no swap target; the page's worker banner still shows an offline worker.
        return RedirectResponse(redirect_to, status_code=303)
    return render(request, BUTTON_TEMPLATE, {"manga_id": manga_id, "notice": message, "notice_level": level})


@router.post(
    constants.CHECK_NOW_LIBRARY,
    summary="Check the whole Library for new chapters now",
    description=(
        "Used by the \"Check Library now\" button, so users do not have to wait for the next scheduled "
        "check to see new chapters and volumes of every monitored manga. The background worker runs the "
        "check; the notification tells the user whether it was queued, is already queued or running, or "
        "starts once the worker is back online."
    ),
)
def check_library_now(
    request: Request,
    db: Session = Depends(get_db),
    services: AppServices = Depends(get_services),
    user: Optional[User] = Depends(current_user),
) -> Response:
    return _request_check(request, db, services, user, None, "the whole Library", "/")


@router.post(
    constants.CHECK_NOW_MANGA,
    summary="Check one manga for new chapters now",
    description=(
        "Used by the \"Check now\" button on a manga's page, so a user who expects a new chapter can look "
        "for it straight away. The background worker runs the check; the notification tells the user "
        "whether it was queued, is already queued or running, or starts once the worker is back online."
    ),
)
def check_manga_now(
    request: Request,
    manga_id: int = Path(description="Library id of the manga to check, as shown in its page address."),
    db: Session = Depends(get_db),
    services: AppServices = Depends(get_services),
    user: Optional[User] = Depends(current_user),
) -> Response:
    if db.get(Manga, manga_id) is None:
        if is_htmx(request):
            return render(
                request,
                "partials/notification.html",
                {"message": MANGA_NOT_FOUND_MESSAGE, "level": "error"},
                status_code=404,
            )
        return render(
            request,
            "error.html",
            {"status_code": 404, "title": "Manga not found", "message": MANGA_NOT_FOUND_MESSAGE},
            status_code=404,
        )
    return _request_check(
        request, db, services, user, manga_id, "this manga", constants.MANGA_DETAIL.format(manga_id=manga_id)
    )
