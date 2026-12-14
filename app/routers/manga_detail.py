"""The manga detail page."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path as FilePath, PurePosixPath
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import constants, error_response, render
from app.dependencies import current_user, get_db, get_services, get_settings, is_htmx
from app.routers.library_dashboard import LIBRARY_COVER
from app.routers.manga_resync import MANGA_RESYNC
from app.routers.manga_monitoring import MANGA_MONITORING
from app.validators import CUSTOM_TITLE_MAX, is_uuid
from config.paths import UnsafePathError, safe_join
from models.models import Chapter, DownloadJob, Manga, User, UserMangaHistory, Volume, utc_now
from services import device_copy
from services.database_utils import run_write
from services.download_manager import ACTIVE_STATES, RUNNING_STATES
from services.download_progress import describe_progress
from services.file_registration import refresh_file_states
from services.interfaces import AppServices, SettingsSnapshot
from services.library_common import (
    CONVERTED_FORMATS,
    NATIVE_FORMATS,
    UNKNOWN_VOLUME_LABEL,
    display_title,
    is_web_link,
    target_format,
    volume_sort_key,
)
from services.worker_requests import KIND_DEVICE_COPY, STATE_FAILED, STATE_PENDING, STATE_RUNNING
from services.worker_status import get_worker_status

router = APIRouter()

MANGA_VOLUME_CHAPTERS = "/manga/{manga_id}/volumes/{volume_id}/chapters"
MANGA_DETAIL_PARTS = "/manga/{manga_id}/parts"
# The HX-Trigger events the page's actions send; matched by value so this page does not import those routers.
MANGA_CHANGED_EVENT = "manga-changed"
JOBS_CHANGED_EVENT = "download-jobs-changed"
# Same cadence as the activity page's job list.
PARTS_REFRESH_SECONDS = 5
# htmx's status for "stop polling this element".
HTMX_STOP_POLLING = 286

DETAIL_TEMPLATE = "manga/detail.html"
CHAPTERS_TEMPLATE = "manga/_chapters.html"
CHAPTERS_PAGE_TEMPLATE = "manga/chapters.html"
PARTS_TEMPLATE = "manga/_parts.html"
DEVICE_COPY_TEMPLATE = "manga/_device_copy.html"
DEVICE_COPY_PAGE_TEMPLATE = "manga/device_copy.html"

# What the device-copy panel shows.
COPY_STORED = "stored"
COPY_UNAVAILABLE = "unavailable"
COPY_READY = "ready"
COPY_WAITING = "waiting"
COPY_CONVERTING = "converting"
COPY_FAILED = "failed"
COPY_NONE = "none"
COPY_POLLING_STATES = frozenset({COPY_WAITING, COPY_CONVERTING})

MANGA_NOT_FOUND_MESSAGE = "That manga is not in the Library."
VOLUME_NOT_FOUND_MESSAGE = "That volume is not part of this manga."
VOLUME_FILE_NOT_FOUND_MESSAGE = "That volume has no file in the Library."
DEVICE_COPY_NOT_READY_MESSAGE = "That copy is not ready yet."

MANGADEX_TITLE_URL = "https://mangadex.org/title/{mangadex_id}"
_MANGADEX_URL_PREFIX = "https://mangadex.org/"

FORMAT_LABELS = {"epub": "EPUB", "cbz": "CBZ", "pdf": "PDF", "mobi": "MOBI", "azw3": "AZW3"}
FORMAT_CHOICES = tuple(value for value in FORMAT_LABELS if value in NATIVE_FORMATS | CONVERTED_FORMATS)
# By file suffix, so the browser offers a matching reader app; unknown suffixes are sent as plain bytes.
EBOOK_MEDIA_TYPES = {
    ".epub": "application/epub+zip",
    ".cbz": "application/vnd.comicbook+zip",
    ".pdf": "application/pdf",
    ".mobi": "application/x-mobipocket-ebook",
    ".azw3": "application/vnd.amazon.ebook",
}
DEFAULT_MEDIA_TYPE = "application/octet-stream"
FILE_STATE_LABELS = {
    "missing": "Missing",
    "queued": "Queued",
    "downloaded": "Downloaded",
    "file-not-found": "File not found",
}


def _names(values: Any) -> list[str]:
    # Older records may hold MangaDex objects with a name instead of plain names.
    names = []
    for value in values or []:
        name = value.get("name") if isinstance(value, dict) else value
        if isinstance(name, str) and name.strip() and name not in names:
            names.append(name)
    return names


def _alternative_titles(manga: Manga, shown: str) -> list[tuple[str, str]]:
    seen = {shown}
    titles = []
    for language, title in (manga.titles or {}).items():
        if isinstance(title, str) and title.strip() and title not in seen:
            seen.add(title)
            titles.append((language, title))
    return titles


def _mangadex_url(manga: Manga) -> Optional[str]:
    # Only mangadex.org links are rendered, so a bad stored value cannot become a javascript: link.
    if manga.mangadex_url and manga.mangadex_url.startswith(_MANGADEX_URL_PREFIX):
        return manga.mangadex_url
    if is_uuid(manga.mangadex_id):
        return MANGADEX_TITLE_URL.format(mangadex_id=manga.mangadex_id)
    return None


def _external_link(manga: Manga) -> Optional[tuple[str, str]]:
    """The publisher link and its host name, or None when the stored value is not a web link."""
    url = manga.external_chapters_url
    if not is_web_link(url):
        return None
    url = url.strip()
    return url, urlsplit(url).hostname or urlsplit(url).netloc


def _record_view(user: Optional[User], manga_id: int) -> None:
    if user is None:
        return

    def write(session: Session) -> None:
        # One row per user and manga keeps the history from growing with every page load.
        entry = session.scalars(
            select(UserMangaHistory)
            .where(UserMangaHistory.user_id == user.id, UserMangaHistory.manga_id == manga_id)
            .order_by(UserMangaHistory.id.desc())
            .limit(1)
        ).first()
        if entry is None:
            session.add(UserMangaHistory(user_id=user.id, manga_id=manga_id, viewed_at=utc_now()))
        else:
            entry.viewed_at = utc_now()

    run_write(write)


def _chapter_order(chapter: Chapter) -> tuple[Any, ...]:
    number = chapter.chapter_number or ""
    return (volume_sort_key(number) if number else float("inf"), number, chapter.publish_date or datetime.max)


def _in_language(settings: SettingsSnapshot) -> Any:
    # Chapters stored without a language were fetched in the Preferred_Language.
    return or_(Chapter.language == settings.preferred_language, Chapter.language.is_(None))


def _not_found(request: Request, message: str = MANGA_NOT_FOUND_MESSAGE) -> Response:
    return error_response(request, 404, message, title="Not found")


def _library_file(library_root: str, file_path: Optional[str]) -> Optional[FilePath]:
    # An unset Library_Root would otherwise resolve against the current directory.
    if not file_path or not library_root.strip():
        return None
    try:
        path = safe_join(library_root, file_path)
    except UnsafePathError:
        return None
    return path if path.is_file() else None


def _cover_url(manga: Manga, settings: SettingsSnapshot) -> str:
    url = LIBRARY_COVER.format(manga_id=manga.id)
    # The file's change time in the address makes the browser load a cover that a resync replaced.
    path = _library_file(settings.library_root, manga.cover_path)
    if path is None:
        return url
    try:
        return f"{url}?v={path.stat().st_mtime_ns}"
    except OSError:
        return url


def _preferred_format(db: Session, user: Optional[User]) -> Optional[str]:
    # The user on request.state may be stale after a profile change in another tab, so read the stored row.
    account = db.get(User, user.id) if user is not None else None
    return account.preferred_format if account is not None else None


def _device_plan(volume: Volume, preferred: Optional[str]) -> device_copy.DevicePlan:
    return device_copy.plan(device_copy.stored_format(volume.file_format, volume.file_path), preferred)


def _page_context(
    db: Session, manga: Manga, settings: SettingsSnapshot, user: Optional[User] = None
) -> dict[str, Any]:
    volumes = db.scalars(
        select(Volume).where(Volume.manga_id == manga.id).order_by(Volume.sort_key, Volume.volume_label)
    ).all()
    preferred = _preferred_format(db, user)
    chapter_total = db.scalar(
        select(func.count(Chapter.id)).where(Chapter.manga_id == manga.id, _in_language(settings))
    )
    title = display_title(manga, settings)
    external_link = _external_link(manga)
    # The Background_Worker changes volumes only while it has a job of this manga.
    downloading = db.scalar(
        select(DownloadJob.id).where(DownloadJob.manga_id == manga.id, DownloadJob.state.in_(ACTIVE_STATES)).limit(1)
    )
    # The worker runs one job at a time, so the oldest running job is the one making progress.
    running = db.scalar(
        select(DownloadJob)
        .where(DownloadJob.manga_id == manga.id, DownloadJob.state.in_(RUNNING_STATES))
        .order_by(DownloadJob.created_at, DownloadJob.id)
        .limit(1)
    )
    return {
        "manga": manga,
        "title": title,
        "alternative_titles": _alternative_titles(manga, title),
        "authors": _names(manga.authors),
        "artists": _names(manga.artists),
        "tags": _names(manga.tags),
        "mangadex_url": _mangadex_url(manga),
        "cover_url": _cover_url(manga, settings),
        "resync_url": MANGA_RESYNC.format(manga_id=manga.id),
        "monitoring_url": MANGA_MONITORING.format(manga_id=manga.id),
        "volumes": volumes,
        "volume_total": len(volumes),
        "chapter_total": chapter_total or 0,
        "external_link": external_link,
        "external_only": not chapter_total and external_link is not None,
        "preferred_language": settings.preferred_language,
        "chapters_url": MANGA_VOLUME_CHAPTERS,
        "unknown_label": UNKNOWN_VOLUME_LABEL,
        "file_state_labels": FILE_STATE_LABELS,
        "format_labels": FORMAT_LABELS,
        "format_choices": FORMAT_CHOICES,
        "default_format": settings.default_format.lower(),
        "target_format": target_format(manga, settings),
        "custom_title_max": CUSTOM_TITLE_MAX,
        "parts_url": MANGA_DETAIL_PARTS.format(manga_id=manga.id),
        "manga_changed_event": MANGA_CHANGED_EVENT,
        "jobs_changed_event": JOBS_CHANGED_EVENT,
        "polling": downloading is not None,
        "download_progress": describe_progress(running.state, running.progress) if running else None,
        "refresh_seconds": PARTS_REFRESH_SECONDS,
        "device_plans": {volume.id: _device_plan(volume, preferred) for volume in volumes if volume.file_path},
    }


@router.get(
    constants.MANGA_DETAIL,
    summary="Manga detail page",
    description=(
        "Shows everything Mangarr knows about one manga in the Library: its MangaDex metadata, its volumes "
        "with their chapters, publish dates and file states, and the controls to download, convert, check, "
        "rename, change the format of or delete it. Opening the page also records the visit in the user's "
        "view history and marks volumes whose files have gone missing from the Library folder."
    ),
)
def manga_detail(
    request: Request,
    manga_id: int = Path(description="Library id of the manga to show, as linked from the Library dashboard."),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
    user: Optional[User] = Depends(current_user),
) -> Response:
    manga = db.get(Manga, manga_id)
    if manga is None:
        return _not_found(request)
    # Before the volumes are read, so the page shows files removed outside Mangarr as not found.
    refresh_file_states(manga)
    _record_view(user, manga_id)
    return render(request, DETAIL_TEMPLATE, _page_context(db, manga, settings, user))


@router.get(
    MANGA_DETAIL_PARTS,
    summary="Refreshed parts of a manga detail page",
    description=(
        "Used by a manga's page after one of its actions changes the manga or queues a download, and "
        "every few seconds while a download of the manga is queued or running, so the title, format, forms "
        "and volume states and buttons on the page show the change without a reload."
    ),
)
def manga_detail_parts(
    request: Request,
    manga_id: int = Path(description="Library id of the manga whose page is refreshed."),
    volumes_only: bool = Query(
        False,
        description=(
            "Used by the manga's page when a download changes or while one is in progress. A download "
            "changes only the volumes, and refreshing the page's forms as well would discard anything typed "
            "into them."
        ),
    ),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
    user: Optional[User] = Depends(current_user),
) -> Response:
    manga = db.get(Manga, manga_id)
    if manga is None:
        # A manga deleted from its own page: polling stops, and the empty body leaves the deletion notice.
        return Response(status_code=HTMX_STOP_POLLING)
    refresh_file_states(manga)
    return render(
        request, PARTS_TEMPLATE, {**_page_context(db, manga, settings, user), "volumes_only": volumes_only}
    )


@router.get(
    MANGA_VOLUME_CHAPTERS,
    summary="Chapters of one volume",
    description=(
        "Used when a user expands a volume on a manga's page, so they can see which chapters the volume "
        "holds, with their numbers, titles and publish dates, without the page loading every chapter up front."
    ),
)
def volume_chapters(
    request: Request,
    manga_id: int = Path(description="Library id of the manga the volume belongs to."),
    volume_id: int = Path(description="Library id of the volume whose chapters are listed."),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    manga = db.get(Manga, manga_id)
    if manga is None:
        return _not_found(request)
    volume = db.get(Volume, volume_id)
    if volume is None or volume.manga_id != manga_id:
        return _not_found(request, VOLUME_NOT_FOUND_MESSAGE)
    chapters = db.scalars(
        select(Chapter).where(
            Chapter.manga_id == manga_id,
            Chapter.volume_label == volume.volume_label,
            _in_language(settings),
        )
    ).all()
    context = {
        "manga": manga,
        "title": display_title(manga, settings),
        "volume": volume,
        "chapters": sorted(chapters, key=_chapter_order),
        "unknown_label": UNKNOWN_VOLUME_LABEL,
    }
    return render(request, CHAPTERS_TEMPLATE if is_htmx(request) else CHAPTERS_PAGE_TEMPLATE, context)


@router.get(
    constants.MANGA_VOLUME_FILE,
    summary="Save a volume's file to the device",
    description=(
        "Used by the Save to device button of a volume on a manga's page, so a signed-in user can keep a "
        "copy of the volume's ebook file from the Library on their own device and read it outside Mangarr."
    ),
)
def volume_file(
    request: Request,
    manga_id: int = Path(description="Library id of the manga the volume belongs to."),
    volume_id: int = Path(description="Library id of the volume whose file is saved."),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
) -> Response:
    manga = db.get(Manga, manga_id)
    if manga is None:
        return _not_found(request)
    volume = db.get(Volume, volume_id)
    if volume is None or volume.manga_id != manga_id:
        return _not_found(request, VOLUME_NOT_FOUND_MESSAGE)
    path = _library_file(settings.library_root, volume.file_path)
    if path is None:
        # So the page, once reloaded, shows the file as not found instead of offering it again.
        refresh_file_states(manga)
        return _not_found(request, VOLUME_FILE_NOT_FOUND_MESSAGE)
    # The stored name, since a symlink inside the Library_Root resolves to a different one.
    name = PurePosixPath(volume.file_path).name
    media_type = EBOOK_MEDIA_TYPES.get(PurePosixPath(name).suffix.lower(), DEFAULT_MEDIA_TYPE)
    return FileResponse(path, media_type=media_type, filename=name)


# Save to device in the user's preferred format


def _volume_with_file(
    request: Request, db: Session, manga_id: int, volume_id: int, settings: SettingsSnapshot
) -> tuple[Manga, Volume, FilePath] | Response:
    manga = db.get(Manga, manga_id)
    if manga is None:
        return _not_found(request)
    volume = db.get(Volume, volume_id)
    if volume is None or volume.manga_id != manga_id:
        return _not_found(request, VOLUME_NOT_FOUND_MESSAGE)
    path = _library_file(settings.library_root, volume.file_path)
    if path is None:
        # So the page, once reloaded, shows the file as not found instead of offering it again.
        refresh_file_states(manga)
        return _not_found(request, VOLUME_FILE_NOT_FOUND_MESSAGE)
    return manga, volume, path


def _cached_copy(request: Request, volume: Volume, path: FilePath, fmt: str) -> tuple[str, FilePath]:
    """The fingerprint of the Library file as it is now, and where its copy in ``fmt`` is kept."""
    fingerprint = device_copy.fingerprint(volume.file_path, path.stat())
    return fingerprint, device_copy.copy_path(request.app.state.config.data_dir, volume.id, fingerprint, fmt)


def _copy_state(req: Any) -> str:
    if req is None:
        return COPY_NONE
    if req.state == STATE_PENDING:
        return COPY_WAITING
    if req.state == STATE_RUNNING:
        return COPY_CONVERTING
    if req.state == STATE_FAILED:
        return COPY_FAILED
    # Completed, but the copy was cleaned up since or belongs to an older version of the file.
    return COPY_NONE


def _device_copy_panel(
    request: Request,
    db: Session,
    manga: Manga,
    volume: Volume,
    settings: SettingsSnapshot,
    plan: device_copy.DevicePlan,
    state: str,
    message: Optional[str] = None,
) -> Response:
    ids = {"manga_id": manga.id, "volume_id": volume.id}
    context = {
        "manga": manga,
        "title": display_title(manga, settings),
        "volume": volume,
        "unknown_label": UNKNOWN_VOLUME_LABEL,
        "copy_state": state,
        "copy_label": device_copy.label(plan.target),
        "stored_label": device_copy.label(device_copy.stored_format(volume.file_format, volume.file_path)),
        "reason": plan.reason,
        "message": message,
        "worker_online": get_worker_status(db, utc_now()).online,
        "polling": state in COPY_POLLING_STATES,
        "refresh_seconds": PARTS_REFRESH_SECONDS,
        "stored_url": constants.MANGA_VOLUME_FILE.format(**ids),
        "copy_url": constants.MANGA_VOLUME_DEVICE_COPY.format(**ids),
        "copy_file_url": constants.MANGA_VOLUME_DEVICE_COPY_FILE.format(**ids),
    }
    return render(request, DEVICE_COPY_TEMPLATE if is_htmx(request) else DEVICE_COPY_PAGE_TEMPLATE, context)


@router.post(
    constants.MANGA_VOLUME_DEVICE_COPY,
    summary="Ask for a volume in the user's preferred format",
    description=(
        "Used by the Save to device button of a volume when the signed-in user's preferred format differs "
        "from the format of the volume's file in the Library, so the user gets a copy in the format their "
        "reader handles without the Library file changing. The background worker makes the copy; the "
        "response tells the user whether it is ready, still being made or waiting for the worker."
    ),
)
def request_device_copy(
    request: Request,
    manga_id: int = Path(description="Library id of the manga the volume belongs to."),
    volume_id: int = Path(description="Library id of the volume the user wants on their device."),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
    services: AppServices = Depends(get_services),
    user: Optional[User] = Depends(current_user),
) -> Response:
    found = _volume_with_file(request, db, manga_id, volume_id, settings)
    if isinstance(found, Response):
        return found
    manga, volume, path = found
    plan = _device_plan(volume, _preferred_format(db, user))
    if plan.kind != device_copy.PLAN_CONVERT:
        state = COPY_UNAVAILABLE if plan.kind == device_copy.PLAN_UNAVAILABLE else COPY_STORED
    else:
        fingerprint, copy = _cached_copy(request, volume, path, plan.target)
        if copy.is_file():
            state = COPY_READY
        else:
            # Reuses the active request for the same copy, so repeated clicks and other users share one conversion.
            req = services.worker_requests.create(
                KIND_DEVICE_COPY,
                device_copy.request_scope(volume.id, plan.target, fingerprint),
                {"volume_id": volume.id, "format": plan.target, "fingerprint": fingerprint},
                user.id if user else None,
            )
            state = _copy_state(req)
    if not is_htmx(request):
        # The status page polls on its own, and reloading it does not ask again.
        return RedirectResponse(constants.MANGA_VOLUME_DEVICE_COPY.format(manga_id=manga_id, volume_id=volume_id), 303)
    return _device_copy_panel(request, db, manga, volume, settings, plan, state)


@router.get(
    constants.MANGA_VOLUME_DEVICE_COPY,
    summary="Progress of a volume copy in the user's preferred format",
    description=(
        "Used by the volume's Save to device panel while the background worker makes a copy in the signed-in "
        "user's preferred format, so the user sees when it is ready to save, why it failed, or that it waits "
        "for the worker, without reloading the page."
    ),
)
def device_copy_status(
    request: Request,
    manga_id: int = Path(description="Library id of the manga the volume belongs to."),
    volume_id: int = Path(description="Library id of the volume whose copy the user is waiting for."),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
    services: AppServices = Depends(get_services),
    user: Optional[User] = Depends(current_user),
) -> Response:
    found = _volume_with_file(request, db, manga_id, volume_id, settings)
    if isinstance(found, Response):
        if is_htmx(request):
            # Shown in place of the panel, and the status stops its polling.
            found.status_code = HTMX_STOP_POLLING
        return found
    manga, volume, path = found
    plan = _device_plan(volume, _preferred_format(db, user))
    message = None
    if plan.kind != device_copy.PLAN_CONVERT:
        state = COPY_UNAVAILABLE if plan.kind == device_copy.PLAN_UNAVAILABLE else COPY_STORED
    else:
        fingerprint, copy = _cached_copy(request, volume, path, plan.target)
        if copy.is_file():
            state = COPY_READY
        else:
            req = services.worker_requests.find_latest(
                KIND_DEVICE_COPY, device_copy.request_scope(volume.id, plan.target, fingerprint)
            )
            state = _copy_state(req)
            message = req.result_message if state == COPY_FAILED else None
    return _device_copy_panel(request, db, manga, volume, settings, plan, state, message)


@router.get(
    constants.MANGA_VOLUME_DEVICE_COPY_FILE,
    summary="Save a volume to the device in the user's preferred format",
    description=(
        "Used by the Save button of a finished copy, so the signed-in user keeps the volume on their own "
        "device in their preferred format and can read it outside Mangarr."
    ),
)
def device_copy_file(
    request: Request,
    manga_id: int = Path(description="Library id of the manga the volume belongs to."),
    volume_id: int = Path(description="Library id of the volume whose copy is saved."),
    db: Session = Depends(get_db),
    settings: SettingsSnapshot = Depends(get_settings),
    user: Optional[User] = Depends(current_user),
) -> Response:
    found = _volume_with_file(request, db, manga_id, volume_id, settings)
    if isinstance(found, Response):
        return found
    _, volume, path = found
    plan = _device_plan(volume, _preferred_format(db, user))
    if plan.kind != device_copy.PLAN_CONVERT:
        return _not_found(request, DEVICE_COPY_NOT_READY_MESSAGE)
    _, copy = _cached_copy(request, volume, path, plan.target)
    if not copy.is_file():
        return _not_found(request, DEVICE_COPY_NOT_READY_MESSAGE)
    name = f"{PurePosixPath(volume.file_path).stem}.{plan.target}"
    return FileResponse(copy, media_type=EBOOK_MEDIA_TYPES.get("." + plan.target, DEFAULT_MEDIA_TYPE), filename=name)
