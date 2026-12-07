"""Adding manga to the Library, one at a time or in bulk."""
from __future__ import annotations

import re
from typing import Optional

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import RedirectResponse, Response

from app import constants, error_response, render
from app.dependencies import current_user, get_services, get_settings, is_htmx
from app.validators import ValidationError
from models.models import User
from services import library_add
from services.errors import NotFoundError
from services.interfaces import AppServices, SettingsSnapshot

router = APIRouter()

RESULT_TEMPLATE = "library_add/add_result.html"
STATUS_TEMPLATE = "library_add/status.html"
STATUS_PAGE_TEMPLATE = "library_add/status_page.html"

# Seconds between refreshes of the bulk-add status view while any item is pending or running.
STATUS_POLL_SECONDS = 5
# Lets the search page's selection store clear the submitted selection.
BULK_ADD_SUBMITTED_EVENT = "mangarr:bulk-add-submitted"
BATCH_NOT_FOUND_MESSAGE = "That bulk add was not found. It may have been cleaned up."
INVALID_BATCH_MESSAGE = "That is not a valid bulk-add id."

_BATCH_ID_RE = re.compile(r"[0-9a-f]{32}")

_RESULT_LEVELS = {
    library_add.OUTCOME_ADDED: "success",
    library_add.OUTCOME_ADDED_NO_CHAPTERS: "info",
    library_add.OUTCOME_ALREADY_IN_LIBRARY: "info",
    library_add.OUTCOME_NOT_FOUND: "error",
}

# The Add button sits inside a search result, but its result belongs with the other notifications.
_TO_NOTIFICATIONS = {"HX-Retarget": "#notifications", "HX-Reswap": "beforeend"}


def _status_url(batch_id: str) -> str:
    return constants.LIBRARY_BULK_ADD_STATUS.format(batch_id=batch_id)


def _status_context(status: library_add.BulkAddStatus) -> dict:
    return {
        "status": status,
        "status_url": _status_url(status.batch_id),
        "poll_seconds": STATUS_POLL_SECONDS,
    }


@router.post(
    constants.LIBRARY_ADD,
    summary="Add one manga to the Library",
    description=(
        "Used by the Add button on a search result, so a user can start tracking and downloading a manga. "
        "The notification tells the user whether the manga was added, was already in the Library (with a "
        "link to it), has no chapters yet in the preferred language, or was not found on MangaDex."
    ),
)
async def add_one(
    request: Request,
    ref: str = Form(
        "",
        description=(
            "The MangaDex ID of the manga, or a mangadex.org link that contains it. Identifies which "
            "manga to fetch from MangaDex and add."
        ),
    ),
    user: Optional[User] = Depends(current_user),
    settings: SettingsSnapshot = Depends(get_settings),
    services: AppServices = Depends(get_services),
) -> Response:
    result = await library_add.add_manga(
        ref, user, services.mangadex_client, settings, services.download_queue
    )
    detail_url = (
        constants.MANGA_DETAIL.format(manga_id=result.manga_id) if result.manga_id is not None else None
    )
    status_code = 404 if result.outcome == library_add.OUTCOME_NOT_FOUND else 200
    if not is_htmx(request):
        if detail_url is None:
            return error_response(request, status_code, result.message, title="Manga not found")
        return RedirectResponse(detail_url, status_code=303)
    return render(
        request,
        RESULT_TEMPLATE,
        {
            "message": result.message,
            "level": _RESULT_LEVELS[result.outcome],
            "detail_url": detail_url,
            "link_label": "Open the manga" if result.added else "Open the existing manga",
        },
        status_code=status_code,
        headers=_TO_NOTIFICATIONS,
    )


@router.post(
    constants.LIBRARY_BULK_ADD,
    summary="Add several manga to the Library in the background",
    description=(
        f"Used by the search page to add a selection of up to {library_add.BULK_ADD_LIMIT} manga in one "
        "action. The background worker adds each manga, so the user is taken straight to a status view "
        "that shows how each one went. A larger selection is rejected as a whole."
    ),
)
def add_bulk(
    request: Request,
    refs: list[str] = Form(
        [],
        description=(
            "The selected manga, each as a MangaDex ID or a mangadex.org link that contains it. One "
            f"background add is created per manga, up to {library_add.BULK_ADD_LIMIT}."
        ),
    ),
    user: Optional[User] = Depends(current_user),
) -> Response:
    batch_id = library_add.enqueue_bulk_add(refs, user)
    url = _status_url(batch_id)
    if not is_htmx(request):
        return RedirectResponse(url, status_code=303)
    status = library_add.bulk_add_status(batch_id)
    context = _status_context(status)
    context["notice"] = f"Queued {len(status.items)} manga to add."
    # Swapped into the page body and pushed, so a reload or a shared link shows the same view.
    headers = {
        "HX-Retarget": "#main",
        "HX-Reswap": "innerHTML",
        "HX-Push-Url": url,
        "HX-Trigger": BULK_ADD_SUBMITTED_EVENT,
    }
    return render(request, STATUS_TEMPLATE, context, headers=headers)


@router.get(
    constants.LIBRARY_BULK_ADD_STATUS,
    summary="Show how a bulk add is going",
    description=(
        "Used by the bulk-add status view, which refreshes itself while any manga is still waiting or being "
        "added. Shows, for each selected manga, whether it is pending, added, already in the Library, or "
        "failed with the reason."
    ),
)
def bulk_status(
    request: Request,
    batch_id: str = Path(
        description="Id of the bulk add, as given in the address of its status view after submitting.",
    ),
) -> Response:
    if not _BATCH_ID_RE.fullmatch(batch_id):
        raise ValidationError("batch_id", INVALID_BATCH_MESSAGE)
    try:
        status = library_add.bulk_add_status(batch_id)
    except NotFoundError:
        return error_response(request, 404, BATCH_NOT_FOUND_MESSAGE, title="Bulk add not found")
    # A history restore replaces the whole body, so it needs the full page even though htmx sent it.
    partial = is_htmx(request) and request.headers.get("HX-History-Restore-Request") != "true"
    template = STATUS_TEMPLATE if partial else STATUS_PAGE_TEMPLATE
    return render(request, template, _status_context(status))
