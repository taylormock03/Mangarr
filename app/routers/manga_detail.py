"""The manga detail page."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path as FilePath, PurePosixPath
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import constants, error_response, render
from app.dependencies import current_user, get_db, get_settings, is_htmx
from app.routers.library_dashboard import LIBRARY_COVER
from app.validators import CUSTOM_TITLE_MAX, is_uuid
from config.paths import UnsafePathError, safe_join
from models.models import Chapter, DownloadJob, Manga, User, UserMangaHistory, Volume, utc_now
from services.database_utils import run_write
from services.download_manager import ACTIVE_STATES, RUNNING_STATES
from services.download_progress import describe_progress
from services.file_registration import refresh_file_states
from services.interfaces import SettingsSnapshot
from services.library_common import (
    CONVERTED_FORMATS,
    NATIVE_FORMATS,
    UNKNOWN_VOLUME_LABEL,
    display_title,
    is_web_link,
    target_format,
    volume_sort_key,
)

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

MANGA_NOT_FOUND_MESSAGE = "That manga is not in the Library."
VOLUME_NOT_FOUND_MESSAGE = "That volume is not part of this manga."
VOLUME_FILE_NOT_FOUND_MESSAGE = "That volume has no file in the Library."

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


def _page_context(db: Session, manga: Manga, settings: SettingsSnapshot) -> dict[str, Any]:
    volumes = db.scalars(
        select(Volume).where(Volume.manga_id == manga.id).order_by(Volume.sort_key, Volume.volume_label)
    ).all()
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
        "cover_url": LIBRARY_COVER.format(manga_id=manga.id),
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
    return render(request, DETAIL_TEMPLATE, _page_context(db, manga, settings))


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
) -> Response:
    manga = db.get(Manga, manga_id)
    if manga is None:
        # A manga deleted from its own page: polling stops, and the empty body leaves the deletion notice.
        return Response(status_code=HTMX_STOP_POLLING)
    refresh_file_states(manga)
    return render(request, PARTS_TEMPLATE, {**_page_context(db, manga, settings), "volumes_only": volumes_only})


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
