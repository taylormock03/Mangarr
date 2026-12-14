"""Stop or start monitoring a manga."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import update
from sqlalchemy.orm import Session

from app import constants, error_response, render
from app.dependencies import get_db, is_htmx
from app.validators import ValidationError
from models.models import Manga
from services.database_utils import run_write

router = APIRouter()

MANGA_MONITORING = "/manga/{manga_id}/monitoring"
BUTTON_TEMPLATE = "manga/_monitoring_button.html"
# Matched by value, because the detail page imports this router for the button's address.
MANGA_CHANGED_EVENT = "manga-changed"

MANGA_NOT_FOUND_MESSAGE = "That manga is not in the Library."
INVALID_VALUE_MESSAGE = "The monitoring choice must be true or false."
STOPPED_MESSAGE = "Mangarr no longer checks this manga for new chapters. Its files and volumes are kept."
STARTED_MESSAGE = "Mangarr checks this manga for new chapters again."
_VALUES = {"true": True, "false": False}


def _wanted(raw: str) -> bool:
    value = _VALUES.get(raw.strip().lower())
    if value is None:
        raise ValidationError("monitored", INVALID_VALUE_MESSAGE)
    return value


@router.post(
    MANGA_MONITORING,
    summary="Stop or start monitoring a manga",
    description=(
        "Used by the Stop monitoring / Start monitoring button on a manga's page, so users choose which manga "
        "the scheduled update check looks at for new chapters. The manga's files and volumes stay in the "
        "Library either way, and a Check now on the manga's page still checks it."
    ),
)
def set_monitoring(
    request: Request,
    manga_id: int = Path(description="Library id of the manga to stop or start monitoring."),
    monitored: str = Form(
        "",
        description=(
            'Whether the scheduled update check should look at this manga from now on: "true" or "false".'
        ),
    ),
    db: Session = Depends(get_db),
) -> Response:
    wanted = _wanted(monitored)
    if db.get(Manga, manga_id) is None:
        return error_response(request, 404, MANGA_NOT_FOUND_MESSAGE, title="Manga not found")
    updated = run_write(
        lambda s: s.execute(update(Manga).where(Manga.id == manga_id).values(monitored=wanted)).rowcount
    )
    if not updated:
        # Deleted between the lookup and the write.
        return error_response(request, 404, MANGA_NOT_FOUND_MESSAGE, title="Manga not found")
    if not is_htmx(request):
        return RedirectResponse(constants.MANGA_DETAIL.format(manga_id=manga_id), status_code=303)
    context = {
        "manga_id": manga_id,
        "monitored": wanted,
        "monitoring_url": MANGA_MONITORING.format(manga_id=manga_id),
        "notice": STOPPED_MESSAGE if not wanted else STARTED_MESSAGE,
        "notice_level": "success",
    }
    # The page's status line shows whether the manga is monitored, so the page parts refresh.
    return render(request, BUTTON_TEMPLATE, context, headers={"HX-Trigger": MANGA_CHANGED_EVENT})
