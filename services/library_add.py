"""Library_Service add path: single adds, and the bulk-add hand-off to the Background_Worker."""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Literal, Optional

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.validators import ValidationError, validate_mangadex_ref
from models.models import Chapter, Manga, Volume, WorkerRequest
from services import worker_requests
from services.database_utils import run_write, session_scope
from services.errors import MangaDexNotFoundError, NotFoundError
from services.interfaces import (
    ChapterMeta,
    DownloadQueueProtocol,
    MangaDexClientProtocol,
    MangaMeta,
    SettingsSnapshot,
)
from services.library_common import (
    VolumeData,
    default_folder_name,
    display_title,
    group_chapters,
    manga_folder,
    save_main_cover,
)
from services.library_manage import unique_folder_name

logger = logging.getLogger(__name__)

BULK_ADD_LIMIT = 50

# Bulk-add Worker_Request payload keys; the scope also holds the MangaDex_ID.
PAYLOAD_MANGADEX_ID = "mangadex_id"
PAYLOAD_BATCH_ID = "batch_id"

OUTCOME_ADDED = "added"
OUTCOME_ADDED_NO_CHAPTERS = "added_no_chapters"
OUTCOME_ALREADY_IN_LIBRARY = "already_in_library"
OUTCOME_NOT_FOUND = "not_found"
AddOutcome = Literal["added", "added_no_chapters", "already_in_library", "not_found"]

_MESSAGES = {
    OUTCOME_ADDED: "Added to the Library.",
    OUTCOME_ADDED_NO_CHAPTERS: (
        "Added to the Library. No chapters are available yet in the preferred language."
    ),
    OUTCOME_ALREADY_IN_LIBRARY: "This manga is already in the Library.",
    OUTCOME_NOT_FOUND: "Manga not found on MangaDex.",
}

BulkItemState = Literal["pending", "running", "added", "already_in_library", "failed"]


@dataclass(frozen=True)
class AddResult:
    outcome: AddOutcome
    mangadex_id: str
    # The new record, or the existing one for a duplicate; None when nothing was added.
    manga_id: Optional[int] = None
    title: Optional[str] = None
    language: Optional[str] = None

    @property
    def added(self) -> bool:
        return self.outcome in (OUTCOME_ADDED, OUTCOME_ADDED_NO_CHAPTERS)

    @property
    def message(self) -> str:
        if self.outcome == OUTCOME_ADDED_NO_CHAPTERS and self.language:
            return (
                "Added to the Library. No chapters are available yet "
                f"in the preferred language ({self.language})."
            )
        return _MESSAGES[self.outcome]


@dataclass(frozen=True)
class BulkAddItem:
    request_id: int
    mangadex_id: str
    state: BulkItemState
    # Failure reason, or the notice of an add that needs one.
    message: Optional[str] = None
    manga_id: Optional[int] = None
    title: Optional[str] = None


@dataclass(frozen=True)
class BulkAddStatus:
    batch_id: str
    items: tuple[BulkAddItem, ...]

    @property
    def active(self) -> bool:
        return any(item.state in worker_requests.ACTIVE_STATES for item in self.items)


def _user_id(user: Any) -> Optional[int]:
    # The Web_App passes a User; the Background_Worker only has the id from the payload.
    if user is None or isinstance(user, int):
        return user
    return user.id


def _find_existing(mangadex_id: str, session_factory: Optional[sessionmaker]) -> Optional[int]:
    with session_scope(session_factory) as session:
        return session.scalar(select(Manga.id).where(Manga.mangadex_id == mangadex_id))


def _unique_chapters(chapters: Iterable[ChapterMeta]) -> list[ChapterMeta]:
    # Offset paging can return a chapter twice when MangaDex adds one mid-fetch.
    return list({chapter.id: chapter for chapter in chapters}.values())


def _manga_fields(
    mangadex_id: str, meta: MangaMeta, user_id: Optional[int], settings: SettingsSnapshot
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "user_id": user_id,
        "mangadex_id": mangadex_id,
        "mangadex_url": meta.mangadex_url,
        "title": meta.title,
        "titles": dict(meta.titles),
        "original_language": meta.original_language,
        "authors": list(meta.authors),
        "artists": list(meta.artists),
        "tags": [tag.name for tag in meta.tags],
        "status": meta.status,
        "description": meta.description,
        "monitored": True,
    }
    fields["title"] = display_title(Manga(**fields), settings)
    # Stored so downloads and scans keep using this folder even if the Display_Title changes later.
    fields["folder_name"] = default_folder_name(Manga(**fields), settings) or None
    return fields


async def _save_cover(
    client: MangaDexClientProtocol,
    fields: dict[str, Any],
    settings: SettingsSnapshot,
    cover_file_name: Optional[str],
) -> Optional[str]:
    """Save the main cover before the transaction, so no transaction waits on MangaDex."""
    manga = Manga(**fields)
    try:
        folder = manga_folder(settings.library_root, manga, settings)
    except ValueError as exc:
        logger.warning("Main cover not saved for manga %s: %s", manga.mangadex_id, exc)
        return None
    # An empty name rather than None stops save_main_cover from fetching the metadata again.
    path = await save_main_cover(client, manga, folder, cover_file_name or "")
    if path is None:
        return None
    return path.relative_to(Path(settings.library_root).resolve()).as_posix()


def _free_folder_name(session: Session, manga_id: Optional[int], fields: dict[str, Any]) -> Optional[str]:
    name = fields["folder_name"]
    return unique_folder_name(session, manga_id, fields["mangadex_id"], name) if name else None


def _insert(
    session: Session,
    fields: dict[str, Any],
    volumes: list[VolumeData],
    language: str,
    cover_path: Optional[str],
) -> int:
    manga = Manga(**fields, cover_path=cover_path, cover_retry_pending=cover_path is None)
    for volume in volumes:
        manga.volumes.append(
            Volume(
                volume_label=volume.volume_label,
                sort_key=volume.sort_key,
                chapter_count=volume.chapter_count,
                earliest_chapter_at=volume.earliest_chapter_at,
                latest_chapter_at=volume.latest_chapter_at,
                file_state="missing",
            )
        )
        for chapter in volume.chapters:
            manga.chapters.append(
                Chapter(
                    mangadex_chapter_id=chapter.id,
                    chapter_number=chapter.chapter_number,
                    title=chapter.title,
                    volume_label=volume.volume_label,
                    language=chapter.language or language,
                    publish_date=chapter.publish_date,
                )
            )
    session.add(manga)
    session.flush()
    # Checked again under the write lock the insert took, since another add may have taken the name since.
    folder_name = _free_folder_name(session, manga.id, fields)
    if folder_name != manga.folder_name:
        logger.warning(
            "Folder %r was taken during the add of manga %s; using %r",
            manga.folder_name, manga.mangadex_id, folder_name,
        )
        manga.folder_name = folder_name
        # The cover went into the other manga's folder, so the next update check fetches it again.
        manga.cover_path = None
        manga.cover_retry_pending = True
        session.flush()
    return manga.id


def _remove_manga(manga_id: int, session_factory: Optional[sessionmaker]) -> None:
    # Foreign-key cascades remove the volumes, chapters and any jobs already queued.
    run_write(lambda s: s.execute(delete(Manga).where(Manga.id == manga_id)), session_factory)


async def add_manga(
    ref: str,
    user: Any,
    client: MangaDexClientProtocol,
    settings: SettingsSnapshot,
    download_queue: DownloadQueueProtocol,
    *,
    session_factory: Optional[sessionmaker] = None,
) -> AddResult:
    """Add one manga by MangaDex_ID or mangadex.org link; raises ValidationError for a bad reference.

    MangaDex failures other than "not found" propagate, as does any failure after
    which every Database change of the add has been undone.
    """
    mangadex_id = validate_mangadex_ref(ref)
    existing_id = _find_existing(mangadex_id, session_factory)
    if existing_id is not None:
        return AddResult(OUTCOME_ALREADY_IN_LIBRARY, mangadex_id, existing_id)

    language = settings.preferred_language
    try:
        meta = await client.get_manga(mangadex_id)
        chapters = await client.get_chapters(mangadex_id, language)
    except MangaDexNotFoundError:
        return AddResult(OUTCOME_NOT_FOUND, mangadex_id)

    fields = _manga_fields(mangadex_id, meta, _user_id(user), settings)
    # Chosen before the cover is saved, so the cover lands in the folder the record will store.
    with session_scope(session_factory) as session:
        fields["folder_name"] = _free_folder_name(session, None, fields)
    volumes = group_chapters(_unique_chapters(chapters))
    cover_path = await _save_cover(client, fields, settings, meta.cover_file_name)
    if cover_path is None:
        logger.warning("Main cover of manga %s will be retried on the next update check", mangadex_id)

    try:
        manga_id = run_write(
            lambda s: _insert(s, fields, volumes, language, cover_path), session_factory
        )
    except IntegrityError:
        # Another add of the same manga committed between the pre-check and this insert.
        existing_id = _find_existing(mangadex_id, session_factory)
        if existing_id is None:
            raise
        return AddResult(OUTCOME_ALREADY_IN_LIBRARY, mangadex_id, existing_id)

    if settings.auto_download:
        try:
            for volume in volumes:
                await download_queue.enqueue(manga_id, "one", volume.volume_label)
        except Exception:
            # Queueing is part of the add, so a failure here must not leave the record behind.
            try:
                _remove_manga(manga_id, session_factory)
            except Exception:
                logger.exception("Could not undo the add of manga %s", mangadex_id)
            raise

    outcome = OUTCOME_ADDED if volumes else OUTCOME_ADDED_NO_CHAPTERS
    return AddResult(outcome, mangadex_id, manga_id, fields["title"], language)


def enqueue_bulk_add(
    refs: Iterable[str], user: Any, *, session_factory: Optional[sessionmaker] = None
) -> str:
    """Create one pending bulk-add Worker_Request per manga and return the batch id."""
    refs = list(refs)
    if len(refs) > BULK_ADD_LIMIT:
        raise ValidationError("refs", f"Select at most {BULK_ADD_LIMIT} manga for one bulk add.")
    if not refs:
        raise ValidationError("refs", "Select at least one manga to add.")
    # Validate all first so one bad reference rejects the selection before anything is created.
    mangadex_ids = list(dict.fromkeys(validate_mangadex_ref(ref) for ref in refs))
    batch_id = uuid.uuid4().hex
    worker_requests.create_many(
        worker_requests.KIND_BULK_ADD,
        [
            (mangadex_id, {PAYLOAD_MANGADEX_ID: mangadex_id, PAYLOAD_BATCH_ID: batch_id})
            for mangadex_id in mangadex_ids
        ],
        user_id=_user_id(user),
        session_factory=session_factory,
    )
    return batch_id


def _item_state(req: WorkerRequest) -> tuple[BulkItemState, Optional[str]]:
    message = req.result_message
    if req.state in worker_requests.ACTIVE_STATES:
        return req.state, None
    if req.state == worker_requests.STATE_FAILED or message == OUTCOME_NOT_FOUND:
        return "failed", _MESSAGES.get(message, message) or "The add failed."
    if message == OUTCOME_ALREADY_IN_LIBRARY:
        return "already_in_library", _MESSAGES[message]
    if message == OUTCOME_ADDED_NO_CHAPTERS:
        return "added", _MESSAGES[message]
    return "added", None


def bulk_add_status(
    batch_id: str, *, session_factory: Optional[sessionmaker] = None
) -> BulkAddStatus:
    """Return the per-manga state of a bulk add; raises NotFoundError for an unknown batch."""
    with session_scope(session_factory) as session:
        requests = session.scalars(
            select(WorkerRequest)
            .where(
                WorkerRequest.kind == worker_requests.KIND_BULK_ADD,
                WorkerRequest.payload[PAYLOAD_BATCH_ID].as_string() == batch_id,
            )
            .order_by(WorkerRequest.id)
        ).all()
        if not requests:
            raise NotFoundError(f"bulk add {batch_id} not found")
        library = {
            row.mangadex_id: row
            for row in session.execute(
                select(Manga.mangadex_id, Manga.id, Manga.title).where(
                    Manga.mangadex_id.in_([req.scope for req in requests])
                )
            )
        }
        items = []
        for req in requests:
            state, message = _item_state(req)
            record = library.get(req.scope)
            items.append(
                BulkAddItem(
                    request_id=req.id,
                    mangadex_id=req.scope,
                    state=state,
                    message=message,
                    manga_id=record.id if record else None,
                    title=record.title if record else None,
                )
            )
    return BulkAddStatus(batch_id, tuple(items))
