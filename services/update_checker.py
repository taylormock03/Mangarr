"""Update_Checker: finds new chapters and volumes of library manga (Background_Worker only)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session, sessionmaker

from config.paths import UnsafePathError, safe_join
from models.models import Chapter, Manga, Volume, utc_now
from services import library_manage
from services.database_utils import read_settings_snapshot, run_write, session_scope
from services.errors import MangaDexError, NotFoundError
from services.interfaces import (
    ChapterMeta,
    DownloadQueueProtocol,
    MangaDexClientProtocol,
    MangaMeta,
    SettingsSnapshot,
)
from services.library_common import (
    UNKNOWN_VOLUME_LABEL,
    display_title,
    external_chapters_url,
    group_chapters,
    manga_folder,
    save_main_cover,
)

logger = logging.getLogger(__name__)


@dataclass
class MangaCheckResult:
    manga_id: int
    mangadex_id: str
    new_chapters: int = 0
    new_volumes: list[str] = field(default_factory=list)
    queued_volumes: list[str] = field(default_factory=list)
    metadata_changed: bool = False
    cover_saved: bool = False
    new_unknown_chapters: bool = False
    # True when the manga was deleted between loading and writing the results.
    missing: bool = False
    titles_changed: bool = False
    # Only a resync sets it: the old cover stays when the new one could not be downloaded.
    cover_failed: bool = False


@dataclass
class RunSummary:
    checked: int = 0
    failed: list[str] = field(default_factory=list)
    new_volumes: int = 0
    queued: int = 0


def _label(value: Optional[str]) -> str:
    if isinstance(value, str) and value.strip():
        return value
    return UNKNOWN_VOLUME_LABEL


def _tag_names(meta: MangaMeta) -> list[str]:
    return [tag.name for tag in meta.tags]


def _relative_cover_path(cover: Path, library_root: str) -> str:
    # Stored relative like volume files, so moving the Library_Root keeps the link valid.
    try:
        return cover.relative_to(Path(library_root).resolve()).as_posix()
    except ValueError:
        return str(cover)


def _remove_replaced_cover(old: Optional[str], new: Optional[str], library_root: str) -> None:
    """Delete the previous cover file when a resync saved the new one under another extension."""
    if not old or not new or old == new:
        return
    try:
        new_path = safe_join(library_root, new)
        old_path = safe_join(library_root, old)
    except (UnsafePathError, OSError, ValueError):
        return
    # Only the old cover beside the new one: anything else in the Library may not be Mangarr's.
    if old_path == new_path or old_path.parent != new_path.parent or old_path.stem != "cover":
        return
    try:
        old_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not delete the replaced cover %r: %s", str(old_path), exc)


class UpdateChecker:
    def __init__(
        self,
        client: MangaDexClientProtocol,
        download_queue: Optional[DownloadQueueProtocol] = None,
        session_factory: Optional[sessionmaker] = None,
        clock: Any = None,
    ) -> None:
        self.client = client
        self.download_queue = download_queue
        self.session_factory = session_factory
        self.clock = clock

    def _now(self) -> datetime:
        return self.clock.now() if self.clock is not None else utc_now()

    def _settings(self) -> SettingsSnapshot:
        with session_scope(self.session_factory) as session:
            return read_settings_snapshot(session)

    def _load_manga(self, scope: Optional[int]) -> list[Manga]:
        with session_scope(self.session_factory) as session:
            query = session.query(Manga)
            # An explicit single-manga check runs even when the manga is not Monitored.
            if scope is None:
                query = query.filter(Manga.monitored.is_(True))
            else:
                query = query.filter(Manga.id == scope)
            return query.order_by(Manga.id).all()

    async def run(self, scope: Optional[int] = None) -> RunSummary:
        """Check every Monitored manga, or only the manga with local id ``scope``."""
        settings = self._settings()
        summary = RunSummary()
        for manga in self._load_manga(scope):
            try:
                result = await self.check_manga(manga, settings)
            except Exception as exc:
                summary.failed.append(manga.mangadex_id)
                # MangaDex failures are expected now and then; a traceback only helps for the rest.
                logger.error(
                    "Update check failed for manga %s: %s",
                    manga.mangadex_id,
                    exc,
                    exc_info=not isinstance(exc, MangaDexError),
                )
                continue
            if not result.missing:
                summary.checked += 1
                summary.new_volumes += len(result.new_volumes)
                summary.queued += len(result.queued_volumes)
        logger.info(
            "Update check finished: %d checked, %d failed, %d new volumes, %d queued",
            summary.checked,
            len(summary.failed),
            summary.new_volumes,
            summary.queued,
        )
        return summary

    async def resync(self, manga_id: int) -> MangaCheckResult:
        """Refresh one manga like an update check, plus its titles and its main cover.

        Raises NotFoundError when the manga is not (or no longer) in the Library.
        """
        settings = self._settings()
        found = self._load_manga(manga_id)
        if not found:
            raise NotFoundError(f"manga {manga_id} is not in the Library")
        manga = found[0]
        result = await self.check_manga(manga, settings, resync=True)
        current = self._load_manga(manga_id)
        if result.missing or not current:
            raise NotFoundError(f"manga {manga_id} was deleted during its resync")
        if result.cover_saved:
            _remove_replaced_cover(manga.cover_path, current[0].cover_path, settings.library_root)
        if display_title(current[0], settings) != display_title(manga, settings):
            # Same as a Custom_Title change: the folder follows the Display_Title, or waits for a running job.
            try:
                library_manage.apply_rename(manga_id, session_factory=self.session_factory)
            except Exception:
                # The refreshed data is already stored; a later rename or resync can still move the files.
                logger.exception("Rename of manga %s after its resync failed", manga.mangadex_id)
        return result

    async def check_manga(
        self, manga: Manga, settings: Optional[SettingsSnapshot] = None, *, resync: bool = False
    ) -> MangaCheckResult:
        """Refresh one manga from MangaDex and record its new chapters and volumes.

        ``resync`` also refreshes the titles and always downloads the main cover.
        """
        if settings is None:
            settings = self._settings()
        # All MangaDex calls and the cover file write happen before the write transaction opens.
        meta = await self.client.get_manga(manga.mangadex_id)
        chapters = await self.client.get_chapters(manga.mangadex_id, settings.preferred_language)
        external = await self._external_chapters(manga, settings)
        cover: Optional[str] = None
        if resync or manga.cover_retry_pending:
            cover = await self._retry_cover(manga, meta, settings)

        result = run_write(
            lambda session: self._apply(session, manga, meta, chapters, cover, external, resync),
            self.session_factory,
        )
        if resync and cover is None:
            result.cover_failed = True
        if result.missing or not settings.auto_download or self.download_queue is None:
            return result

        to_queue = list(result.new_volumes)
        if result.new_unknown_chapters and UNKNOWN_VOLUME_LABEL not in to_queue:
            to_queue.append(UNKNOWN_VOLUME_LABEL)
        for label in to_queue:
            job_id = await self.download_queue.enqueue(manga.id, "one", label)
            if job_id is not None:
                result.queued_volumes.append(label)
        return result

    async def _external_chapters(
        self, manga: Manga, settings: SettingsSnapshot
    ) -> Optional[list[ChapterMeta]]:
        # The check is still useful without them; stored chapters are only dropped once MangaDex confirms.
        try:
            return await self.client.get_external_chapters(manga.mangadex_id, settings.preferred_language)
        except MangaDexError as exc:
            logger.warning("External chapters of manga %s could not be fetched: %s", manga.mangadex_id, exc)
            return None

    async def _retry_cover(
        self, manga: Manga, meta: MangaMeta, settings: SettingsSnapshot
    ) -> Optional[str]:
        try:
            folder = manga_folder(settings.library_root, manga, settings)
        except ValueError as exc:
            logger.warning("Cover retry skipped for manga %s: %s", manga.mangadex_id, exc)
            return None
        saved = await save_main_cover(self.client, manga, folder, meta.cover_file_name)
        if saved is None:
            return None
        return _relative_cover_path(saved, settings.library_root)

    def _apply(
        self,
        session: Session,
        manga: Manga,
        meta: MangaMeta,
        fetched: list[ChapterMeta],
        cover: Optional[str],
        external: Optional[list[ChapterMeta]] = None,
        resync: bool = False,
    ) -> MangaCheckResult:
        result = MangaCheckResult(manga_id=manga.id, mangadex_id=manga.mangadex_id)
        record = session.get(Manga, manga.id)
        if record is None:
            result.missing = True
            return result

        result.metadata_changed = self._refresh_metadata(record, meta)
        if resync:
            result.titles_changed = self._refresh_titles(record, meta)
        if cover is not None:
            record.cover_path = cover
            record.cover_retry_pending = False
            result.cover_saved = True

        stored = {
            chapter.mangadex_chapter_id: chapter
            for chapter in session.query(Chapter).filter(Chapter.manga_id == record.id)
        }
        if external is not None:
            record.external_chapters_url = external_chapters_url(external)
            # Adds made before external chapters were left out stored them as downloadable chapters.
            external_ids = {chapter.id for chapter in external} & stored.keys()
            if external_ids:
                session.query(Chapter).filter(
                    Chapter.manga_id == record.id, Chapter.mangadex_chapter_id.in_(external_ids)
                ).delete(synchronize_session=False)
                for chapter_id in external_ids:
                    del stored[chapter_id]
        for item in {chapter.id: chapter for chapter in fetched}.values():
            label = _label(item.volume_label)
            existing = stored.get(item.id)
            if existing is not None:
                # MangaDex often assigns a volume to chapters after release; that can create a new volume.
                if _label(existing.volume_label) != label:
                    existing.volume_label = label
                if item.pages is not None and existing.pages != item.pages:
                    existing.pages = item.pages
                continue
            chapter = Chapter(
                manga_id=record.id,
                mangadex_chapter_id=item.id,
                chapter_number=item.chapter_number,
                title=item.title,
                volume_label=label,
                language=item.language,
                publish_date=item.publish_date,
                pages=item.pages,
            )
            session.add(chapter)
            stored[item.id] = chapter
            result.new_chapters += 1
            if label == UNKNOWN_VOLUME_LABEL:
                result.new_unknown_chapters = True

        volumes = {
            volume.volume_label: volume
            for volume in session.query(Volume).filter(Volume.manga_id == record.id)
        }
        grouped = group_chapters(stored.values())
        for data in grouped:
            volume = volumes.get(data.volume_label)
            if volume is None:
                session.add(
                    Volume(
                        manga_id=record.id,
                        volume_label=data.volume_label,
                        sort_key=data.sort_key,
                        chapter_count=data.chapter_count,
                        earliest_chapter_at=data.earliest_chapter_at,
                        latest_chapter_at=data.latest_chapter_at,
                        file_state="missing",
                    )
                )
                result.new_volumes.append(data.volume_label)
                continue
            if volume.chapter_count != data.chapter_count:
                volume.chapter_count = data.chapter_count
            if volume.earliest_chapter_at != data.earliest_chapter_at:
                volume.earliest_chapter_at = data.earliest_chapter_at
            if volume.latest_chapter_at != data.latest_chapter_at:
                volume.latest_chapter_at = data.latest_chapter_at
        grouped_labels = {data.volume_label for data in grouped}
        for label, volume in volumes.items():
            # Kept rather than deleted: the volume may still have a file on disk.
            if label not in grouped_labels and volume.chapter_count:
                volume.chapter_count = 0

        if result.new_volumes:
            record.latest_new_volume_at = self._now()
        return result

    @staticmethod
    def _refresh_metadata(record: Manga, meta: MangaMeta) -> bool:
        # Titles and the original language are left alone: they decide the folder name,
        # and moving files belongs to the rename feature.
        updates: dict[str, Any] = {
            "description": meta.description,
            "authors": list(meta.authors),
            "artists": list(meta.artists),
            "tags": _tag_names(meta),
            "mangadex_url": meta.mangadex_url,
        }
        if meta.status:
            updates["status"] = meta.status
        changed = False
        for name, value in updates.items():
            if getattr(record, name) != value:
                setattr(record, name, value)
                changed = True
        return changed

    @staticmethod
    def _refresh_titles(record: Manga, meta: MangaMeta) -> bool:
        # Only a resync does this, because it renames the folder when the Display_Title changes.
        changed = False
        # An empty answer keeps the stored titles, which the Display_Title and folder name come from.
        if meta.titles and record.titles != dict(meta.titles):
            record.titles = dict(meta.titles)
            changed = True
        if meta.original_language and record.original_language != meta.original_language:
            record.original_language = meta.original_language
            changed = True
        return changed
