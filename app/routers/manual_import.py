"""Manual import of manga files (Administrators only)."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import constants, error_response, render
from app.dependencies import current_user, get_services, get_settings, is_htmx, require_admin
from app.routers.search import PLACEHOLDER_COVER_URL, SEARCH_COVER
from app.validators import SEARCH_QUERY_MAX, ValidationError, is_uuid, validate_search_query
from config.paths import import_dir
from models.models import Manga, User, Volume, WorkerRequest, utc_now
from services import manual_import, worker_requests
from services.database_utils import session_scope
from services.errors import MangaDexNotFoundError, NotFoundError
from services.interfaces import AppServices, MangaMeta, SettingsSnapshot
from services.library_common import UNKNOWN_VOLUME_LABEL, display_title, group_chapters
from services.worker_status import get_worker_status

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)])

IMPORT_UPLOADS = "/import/uploads"
IMPORT_MATCH = "/import/match"
IMPORT_CONFIRM = "/import/confirm"
IMPORT_REQUEST = "/import/requests/{request_id}"

PAGE_TEMPLATE = "import/index.html"
ENTRIES_TEMPLATE = "import/_entries.html"
MATCH_TEMPLATE = "import/match.html"
DIALOG_TEMPLATE = "import/_overwrite_dialog.html"
STATUS_TEMPLATE = "import/_status.html"
STATUS_PAGE_TEMPLATE = "import/status_page.html"

UPLOAD_FIELD = "files"
# One folder of page images can easily hold a few hundred files.
MAX_UPLOAD_FILES = 2000
MAX_UPLOAD_FIELDS = 10
# Room for the multipart boundaries and part headers around the files themselves.
_FORM_OVERHEAD_BYTES = 1024 * 1024
CANDIDATE_COUNT = 5
STATUS_POLL_SECONDS = 2
VOLUME_PREVIEW_COUNT = 12
YES = "yes"

ENTRY_NOT_FOUND_MESSAGE = "That file is no longer waiting to be imported."
REQUEST_NOT_FOUND_MESSAGE = "That import is not known."
NO_MANGA_MESSAGE = "Choose the manga this file belongs to."
MANGA_NOT_ON_MANGADEX_MESSAGE = "That manga was not found on MangaDex. Search again and choose another."
NO_VOLUMES_MESSAGE = (
    "MangaDex lists no chapters of this manga in {language}, so there is no volume to import into."
)
UPLOAD_UNREADABLE_MESSAGE = "The upload could not be read. Try again."
OFFLINE_NOTICE = "The import starts when the background worker is back online."

_ORIGIN_LABELS = {manual_import.ORIGIN_FOLDER: "Import folder", manual_import.ORIGIN_UPLOAD: "Upload"}

_UPLOAD_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": [UPLOAD_FIELD],
                    "properties": {
                        UPLOAD_FIELD: {
                            "type": "array",
                            "items": {"type": "string", "format": "binary"},
                            "description": (
                                "Ebook files (EPUB, CBZ, PDF, MOBI, AZW3) or the files of a folder, sent with "
                                "their folder path as the file name, that the Administrator wants to import "
                                "into the Library. Page images in a folder become one volume."
                            ),
                        },
                        constants.CSRF_FORM_FIELD: {
                            "type": "string",
                            "description": (
                                "The Session's CSRF_Token, needed when the form is sent without the "
                                "X-CSRF-Token header."
                            ),
                        },
                    },
                }
            }
        },
    }
}


@dataclass(frozen=True)
class EntryView:
    source: str
    name: str
    location: str
    kind: str
    size: str
    origin: str
    match_url: str


@dataclass(frozen=True)
class CandidateView:
    mangadex_id: str
    title: str
    year: Optional[int]
    status: Optional[str]
    cover_url: str
    library_url: Optional[str]
    # Labels of the volumes the Library already has for it, as a hint for the volume field.
    volumes: Optional[str]


def _data_dir(request: Request) -> Path:
    return request.app.state.config.data_dir


def _size_label(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} bytes"


def _kind_label(entry: manual_import.ImportEntry) -> str:
    if entry.kind == manual_import.KIND_IMAGES:
        count = len(entry.images)
        return f"{count} page image{'s' if count != 1 else ''}, imported as one CBZ"
    return entry.suffix.lstrip(".").upper()


def _match_url(source: str, q: str = "") -> str:
    params = [("source", source)] + ([("q", q)] if q else [])
    return IMPORT_MATCH + "?" + urlencode(params)


def _entry_view(entry: manual_import.ImportEntry) -> EntryView:
    return EntryView(
        source=entry.source,
        name=entry.name,
        location=entry.relative,
        kind=_kind_label(entry),
        size=_size_label(entry.size),
        origin=_ORIGIN_LABELS[entry.origin],
        match_url=_match_url(entry.source),
    )


def _entries_context(request: Request) -> dict[str, Any]:
    return {"entries": [_entry_view(entry) for entry in manual_import.list_entries(_data_dir(request))]}


def _not_found(request: Request, message: str) -> Response:
    return error_response(request, 404, message, title="Not found")


def _yes(raw: str, field: str) -> bool:
    value = raw.strip().lower()
    if value not in ("", YES):
        raise ValidationError(field, f"{field} must be empty or \"{YES}\".")
    return value == YES


# --- The import page -----------------------------------------------------------


@router.get(
    constants.IMPORT,
    summary="Manual import page",
    description=(
        "Lets Administrators bring manga files Mangarr did not download into the Library: files they upload "
        "from the browser and files they placed in the import folder of the Data_Directory. Each waiting "
        "file is listed so it can be matched to a manga and its volumes."
    ),
)
def import_page(request: Request) -> Response:
    folder = import_dir(_data_dir(request))
    try:
        # Created here, so the Administrator has a folder to drop files into after a first look.
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create the import folder %s: %s", folder, exc)
    context = {
        **_entries_context(request),
        "import_folder": str(folder),
        "upload_url": IMPORT_UPLOADS,
        "upload_field": UPLOAD_FIELD,
        "limit_mb": request.app.state.config.import_max_upload_mb,
        "ebook_types": "EPUB, CBZ, PDF, MOBI and AZW3",
        "image_types": "JPG, PNG, WEBP and GIF",
    }
    return render(request, PAGE_TEMPLATE, context)


@router.post(
    IMPORT_UPLOADS,
    summary="Upload files to import",
    description=(
        "Used by the upload form of the import page, so Administrators can import files from the device "
        "they are using. The files wait on the import page until they are matched to a manga; uploads "
        "larger than the configured limit are refused."
    ),
    openapi_extra=_UPLOAD_BODY,
)
async def upload_files(request: Request) -> Response:
    limit = request.app.state.config.import_max_upload_mb * 1024 * 1024
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit + _FORM_OVERHEAD_BYTES:
        return error_response(
            request, 413, manual_import.TOO_LARGE_MESSAGE.format(limit=limit // (1024 * 1024)), title="Too large"
        )
    try:
        async with request.form(max_files=MAX_UPLOAD_FILES, max_fields=MAX_UPLOAD_FIELDS) as form:
            parts = [
                (value.filename or "", value.file)
                for key, value in form.multi_items()
                if key == UPLOAD_FIELD and isinstance(value, UploadFile)
            ]
            # In the threadpool, so other pages keep loading while a large upload is written out.
            token = await run_in_threadpool(manual_import.save_upload, _data_dir(request), parts, limit)
    except manual_import.UploadError as exc:
        return error_response(request, exc.status_code, exc.message, title="Upload refused")
    except StarletteHTTPException as exc:
        logger.warning("An import upload could not be parsed: %s", exc.detail)
        return error_response(request, 400, UPLOAD_UNREADABLE_MESSAGE, title="Upload refused")
    if not is_htmx(request):
        return RedirectResponse(constants.IMPORT, status_code=303)
    context = _entries_context(request)
    added = sum(1 for entry in context["entries"] if entry.source.startswith(f"upload:{token}/"))
    context["notice_level"] = "success"
    context["notice"] = (
        f"Upload saved: {added} file{'s' if added != 1 else ''} to import. "
        "Choose Match next to a file to pick its manga and volumes."
    )
    return render(request, ENTRIES_TEMPLATE, context)


# --- Matching ------------------------------------------------------------------


def _library_matches(mangadex_ids: list[str]) -> dict[str, tuple[int, list[str]]]:
    if not mangadex_ids:
        return {}
    with session_scope() as session:
        rows = session.execute(select(Manga.id, Manga.mangadex_id).where(Manga.mangadex_id.in_(mangadex_ids))).all()
        found: dict[str, tuple[int, list[str]]] = {}
        for manga_id, mangadex_id in rows:
            labels = list(
                session.scalars(
                    select(Volume.volume_label)
                    .where(Volume.manga_id == manga_id)
                    .order_by(Volume.sort_key, Volume.volume_label)
                )
            )
            found[mangadex_id] = (manga_id, labels)
    return found


def _volume_preview(labels: list[str]) -> str:
    shown = labels[:VOLUME_PREVIEW_COUNT]
    text = ", ".join(shown)
    return text + (f" and {len(labels) - len(shown)} more" if len(labels) > len(shown) else "")


def _cover_url(meta: MangaMeta) -> str:
    if not meta.cover_file_name:
        return PLACEHOLDER_COVER_URL
    return SEARCH_COVER.format(manga_id=quote(meta.id, safe=""), file_name=quote(meta.cover_file_name, safe=""))


async def _match_context(
    services: AppServices,
    settings: SettingsSnapshot,
    entry: manual_import.ImportEntry,
    q: str,
    selected: str = "",
) -> dict[str, Any]:
    query = validate_search_query(q) if q.strip() else manual_import.guess_title(entry)[:SEARCH_QUERY_MAX]
    page = await services.mangadex_client.search_title(query, 0, CANDIDATE_COUNT)
    library = _library_matches([meta.id for meta in page.items])
    candidates = []
    for meta in page.items:
        manga_id, labels = library.get(meta.id, (None, []))
        candidates.append(
            CandidateView(
                mangadex_id=meta.id,
                title=display_title(meta, settings) or meta.id,
                year=meta.year,
                status=meta.status,
                cover_url=_cover_url(meta),
                library_url=constants.MANGA_DETAIL.format(manga_id=manga_id) if manga_id is not None else None,
                volumes=_volume_preview(labels) if labels else None,
            )
        )
    return {
        "entry": _entry_view(entry),
        "query": query,
        "candidates": candidates,
        "selected": selected or (candidates[0].mangadex_id if candidates else ""),
        "match_url": IMPORT_MATCH,
        "confirm_url": IMPORT_CONFIRM,
        "import_url": constants.IMPORT,
        "values": {"volumes": "", "whole": False},
        "errors": {},
    }


_SOURCE_DESCRIPTION = (
    "The waiting file or folder the Administrator chose on the import page, as listed there."
)
_Q_DESCRIPTION = (
    "Title to search MangaDex for when the guess from the file name found the wrong manga, so the "
    "Administrator can correct the match. Empty uses the guess."
)


@router.get(
    IMPORT_MATCH,
    summary="Match a file to a manga",
    description=(
        "Used by the Match link of a waiting file. It shows the MangaDex manga whose titles best match the "
        "file or folder name, so the Administrator can confirm one, search again when the guess is wrong, "
        "and say which volumes the file holds."
    ),
)
async def match_page(
    request: Request,
    source: str = Query(description=_SOURCE_DESCRIPTION),
    q: str = Query("", description=_Q_DESCRIPTION),
    services: AppServices = Depends(get_services),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    try:
        entry = manual_import.resolve_entry(_data_dir(request), source)
    except NotFoundError:
        return _not_found(request, ENTRY_NOT_FOUND_MESSAGE)
    return render(request, MATCH_TEMPLATE, await _match_context(services, settings, entry, q))


# --- Confirming ----------------------------------------------------------------


async def _volumes_for(
    mangadex_id: str, services: AppServices, settings: SettingsSnapshot
) -> tuple[Optional[int], list[tuple[str, float]]]:
    """The Library id (None when not added yet) and the volumes the file can be linked to."""
    with session_scope() as session:
        manga_id = session.scalar(select(Manga.id).where(Manga.mangadex_id == mangadex_id))
        if manga_id is not None:
            rows = session.execute(
                select(Volume.volume_label, Volume.sort_key)
                .where(Volume.manga_id == manga_id)
                .order_by(Volume.sort_key, Volume.volume_label)
            ).all()
            return manga_id, [(label, key) for label, key in rows]
    try:
        chapters = await services.mangadex_client.get_chapters(mangadex_id, settings.preferred_language)
    except MangaDexNotFoundError:
        raise ValidationError("mangadex_id", MANGA_NOT_ON_MANGADEX_MESSAGE) from None
    # Grouped as the add will group them, so the labels chosen here exist once the manga is added.
    unique = list({chapter.id: chapter for chapter in chapters}.values())
    return None, [(volume.volume_label, volume.sort_key) for volume in group_chapters(unique)]


def _status_context(req: WorkerRequest, online: bool) -> dict[str, Any]:
    payload = req.payload or {}
    manga_url = None
    if req.state == worker_requests.STATE_COMPLETED:
        with session_scope() as session:
            manga_id = session.scalar(select(Manga.id).where(Manga.mangadex_id == payload.get("mangadex_id")))
        if manga_id is not None:
            manga_url = constants.MANGA_DETAIL.format(manga_id=manga_id)
    active = req.state in worker_requests.ACTIVE_STATES
    return {
        "import_request": req,
        "active": active,
        "status_url": IMPORT_REQUEST.format(request_id=req.id),
        "poll_seconds": STATUS_POLL_SECONDS,
        "offline_notice": OFFLINE_NOTICE if active and not online else None,
        "manga_url": manga_url,
        "import_url": constants.IMPORT,
    }


def _worker_online() -> bool:
    with session_scope() as session:
        return get_worker_status(session, utc_now()).online


_MANGADEX_ID_DESCRIPTION = (
    "MangaDex_ID of the manga the Administrator confirmed for the file; a manga not yet in the Library is "
    "added with the import."
)
_VOLUMES_DESCRIPTION = (
    "Which volumes the file holds, such as \"3\", \"1-3\" or \"1, 2, 5\", so each one is linked to the "
    "file and not downloaded again. Ignored when the whole manga is chosen."
)
_WHOLE_DESCRIPTION = "\"yes\" when the file holds every volume of the manga."
_OVERWRITE_DESCRIPTION = (
    "\"yes\" once the Administrator agreed to replace the files the chosen volumes already have."
)


@router.post(
    IMPORT_CONFIRM,
    summary="Import a file into the Library",
    description=(
        "Used by the Import button after matching, so the file becomes the Library file of the chosen "
        "volumes. When those volumes already have a file, the Administrator is asked first whether to "
        "replace it; while one of them is queued or downloading the import is refused. The background "
        "worker moves the file into the manga's folder."
    ),
)
async def confirm_import(
    request: Request,
    source: str = Form(description=_SOURCE_DESCRIPTION),
    mangadex_id: str = Form("", description=_MANGADEX_ID_DESCRIPTION),
    volumes: str = Form("", description=_VOLUMES_DESCRIPTION),
    whole: str = Form("", description=_WHOLE_DESCRIPTION),
    overwrite: str = Form("", description=_OVERWRITE_DESCRIPTION),
    q: str = Form("", description=_Q_DESCRIPTION),
    services: AppServices = Depends(get_services),
    settings: SettingsSnapshot = Depends(get_settings),
    user: Optional[User] = Depends(current_user),
) -> Response:
    try:
        entry = manual_import.resolve_entry(_data_dir(request), source)
    except NotFoundError:
        return _not_found(request, ENTRY_NOT_FOUND_MESSAGE)
    mangadex_id = mangadex_id.strip().lower()
    try:
        whole_manga = _yes(whole, "whole")
        replace = _yes(overwrite, "overwrite")
        if not is_uuid(mangadex_id):
            raise ValidationError("mangadex_id", NO_MANGA_MESSAGE)
        manga_id, available = await _volumes_for(mangadex_id, services, settings)
        if not available:
            raise ValidationError("volumes", NO_VOLUMES_MESSAGE.format(language=settings.preferred_language))
        chosen = manual_import.parse_volume_spec(volumes, whole_manga, available)
    except ValidationError as exc:
        if is_htmx(request):
            return error_response(request, 422, exc.message)
        context = await _match_context(services, settings, entry, q, mangadex_id)
        context["values"] = {"volumes": volumes, "whole": whole.strip().lower() == YES}
        context["errors"] = {exc.field: exc.message}
        return render(request, MATCH_TEMPLATE, context, status_code=422)

    if manga_id is not None:
        with session_scope() as session:
            conflicts = manual_import.find_conflicts(session, manga_id, chosen)
        if conflicts.busy:
            return error_response(request, 409, manual_import.busy_message(conflicts.busy), title="Volume busy")
        if conflicts.existing and not replace:
            # Nothing is queued until the Administrator agrees to replace the existing files.
            context = {
                "conflicts": [
                    ("The Unknown volume" if label == UNKNOWN_VOLUME_LABEL else f"Volume {label}", name)
                    for label, name in conflicts.existing
                ],
                "fields": {
                    "source": source,
                    "mangadex_id": mangadex_id,
                    "volumes": volumes,
                    "whole": YES if whole_manga else "",
                    "q": q,
                },
                "confirm_url": IMPORT_CONFIRM,
                "back_url": _match_url(source, q),
                "embedded": is_htmx(request),
            }
            if is_htmx(request):
                return render(request, DIALOG_TEMPLATE, context)
            return render(request, STATUS_PAGE_TEMPLATE, {**context, "partial": DIALOG_TEMPLATE})

    payload = {"source": source, "mangadex_id": mangadex_id, "labels": chosen, "overwrite": replace}
    req = services.worker_requests.create(
        worker_requests.KIND_IMPORT, mangadex_id, payload, user.id if user else None
    )
    if not is_htmx(request):
        return RedirectResponse(IMPORT_REQUEST.format(request_id=req.id), status_code=303)
    return render(request, STATUS_TEMPLATE, _status_context(req, _worker_online()))


@router.get(
    IMPORT_REQUEST,
    summary="Progress of an import",
    description=(
        "Used by the import status panel, which refreshes itself until the background worker has moved the "
        "file into the Library, so the Administrator sees whether the import worked and can open the manga."
    ),
)
def import_status(
    request: Request,
    request_id: int = PathParam(description="The import the page waits for, as returned by the Import button."),
) -> Response:
    with session_scope() as session:
        req = session.get(WorkerRequest, request_id)
        if req is not None:
            session.expunge(req)
    if req is None or req.kind != worker_requests.KIND_IMPORT:
        return _not_found(request, REQUEST_NOT_FOUND_MESSAGE)
    context = _status_context(req, _worker_online())
    if is_htmx(request):
        return render(request, STATUS_TEMPLATE, context)
    return render(request, STATUS_PAGE_TEMPLATE, {**context, "partial": STATUS_TEMPLATE})
