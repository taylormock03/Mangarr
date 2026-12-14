"""Download_Job queue: row operations for the Web_App and the serial job runner for the Background_Worker.

Every database step runs in its own short transaction, so no transaction is
open while the Downloader or the Converter runs or while files are touched.
"""
from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.validators import is_uuid
from config.paths import safe_join
from models.models import AppSettings, DownloadJob, Manga, Volume, utc_now
from services.database_utils import BUSY_TIMEOUT_MS, _is_locked, read_settings_snapshot, run_write, session_scope
from services.download_progress import ProgressTracker, RunPlan, converting_snapshot, plan_runs
from services.errors import ConflictError, ConversionError, DownloadError, MangaDexError, NotFoundError
from services.file_registration import find_volume_file
from services.interfaces import CancelOutcome, DownloaderResult, DownloadScope, SettingsSnapshot
from services.library_common import is_converted_format, manga_folder, target_format

logger = logging.getLogger(__name__)

SCOPE_ONE = "one"
SCOPE_MISSING = "missing"
SCOPE_ALL = "all"
SCOPE_CONVERT = "convert"
SCOPES = frozenset({SCOPE_ONE, SCOPE_MISSING, SCOPE_ALL, SCOPE_CONVERT})

STATE_QUEUED = "queued"
STATE_DOWNLOADING = "downloading"
STATE_CONVERTING = "converting"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"
RUNNING_STATES = (STATE_DOWNLOADING, STATE_CONVERTING)
ACTIVE_STATES = (STATE_QUEUED, *RUNNING_STATES)

FILE_MISSING = "missing"
FILE_QUEUED = "queued"
FILE_DOWNLOADED = "downloaded"

# Well inside the 10 seconds allowed between a cancel request and the subprocess ending.
CANCEL_POLL_SECONDS = 2.0
COVER_FORMATS = frozenset({"epub", "mobi", "azw3"})
TIMEOUT_MESSAGE = "The Downloader ran longer than 120 minutes and was stopped."
# Often enough for a bar the pages poll every 5 seconds, rare enough to keep writes cheap.
PROGRESS_WRITE_SECONDS = 3.0
# Inside the Library_Root so the finished file moves into place atomically; safe_name strips
# leading dots, so no manga folder can take this name.
STAGING_DIR = ".mangarr-staging"


def _file_format(volume: Volume) -> str:
    fmt = volume.file_format or Path(volume.file_path or "").suffix
    return fmt.lower().lstrip(".")


def _ordered(volumes: list[Volume]) -> list[Volume]:
    return sorted(volumes, key=lambda v: (v.sort_key, v.volume_label))


def _active_labels(session: Session, manga_id: int, exclude_job_id: Optional[int] = None) -> set[str]:
    query = select(DownloadJob.volume_labels).where(
        DownloadJob.manga_id == manga_id, DownloadJob.state.in_(ACTIVE_STATES)
    )
    if exclude_job_id is not None:
        query = query.where(DownloadJob.id != exclude_job_id)
    return {label for labels in session.scalars(query) for label in labels or ()}


def _mark_volumes_queued(session: Session, manga_id: int, labels: list[str], keep_linked: bool = False) -> None:
    query = update(Volume).where(Volume.manga_id == manga_id, Volume.volume_label.in_(labels))
    if keep_linked:
        # A single-volume re-download is staged, so the current file stays in use until it is replaced.
        query = query.where(~((Volume.file_state == FILE_DOWNLOADED) & Volume.file_path.is_not(None)))
    session.execute(query.values(file_state=FILE_QUEUED).execution_options(synchronize_session=False))


def _release_volumes(session: Session, job: DownloadJob) -> None:
    """Give volumes left queued by a finished job back their file state."""
    # A convert job never marks its volumes queued, since their files stay linked throughout.
    if job.scope == SCOPE_CONVERT or not job.volume_labels:
        return
    volumes = session.scalars(
        select(Volume).where(
            Volume.manga_id == job.manga_id,
            Volume.volume_label.in_(job.volume_labels),
            Volume.file_state == FILE_QUEUED,
        )
    )
    for volume in volumes:
        volume.file_state = FILE_DOWNLOADED if volume.file_path else FILE_MISSING


def _lock_manga(session: Session, manga_id: int) -> bool:
    # A no-op write takes SQLite's write lock first, so the duplicate check and the
    # insert that follow cannot interleave with another web worker doing the same.
    result = session.execute(text("UPDATE manga SET monitored = monitored WHERE id = :id"), {"id": manga_id})
    return result.rowcount == 1


def _downloader_error(result: DownloaderResult) -> Optional[str]:
    if result.timed_out:
        return TIMEOUT_MESSAGE
    if result.returncode == 0:
        return None
    if result.returncode is None:
        return result.error_output or "The Downloader stopped without reporting an exit status."
    return result.error_output or f"The Downloader exited with status {result.returncode}."


class _ProgressWriter:
    """Writes a job's progress snapshots, at most once per PROGRESS_WRITE_SECONDS unless forced."""

    def __init__(self, manager: "DownloadManager", job_id: int, ctx: Any) -> None:
        self._manager = manager
        self._job_id = job_id
        self._ctx = ctx
        self._last: Optional[dict[str, Any]] = None
        self._last_at: Optional[datetime] = None

    def offer(self, snapshot: dict[str, Any], force: bool = False) -> None:
        now = DownloadManager._now(self._ctx)
        if not force:
            if snapshot == self._last:
                return
            # A clock that went back counts as due.
            elapsed = (now - self._last_at).total_seconds() if self._last_at is not None else None
            if elapsed is not None and 0 <= elapsed < PROGRESS_WRITE_SECONDS:
                return
        self._last = dict(snapshot)
        self._last_at = now
        self._manager._write_progress(self._job_id, self._last)


class DownloadManager:
    """Web side: ``enqueue``, ``cancel``, ``retry``. Worker side: ``claim_next_job``, ``run_job``, ``recover_on_startup``."""

    def __init__(
        self,
        session_factory: Optional[sessionmaker] = None,
        *,
        cancel_poll_seconds: float = CANCEL_POLL_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._cancel_poll_seconds = cancel_poll_seconds
        self._current_job_id: Optional[int] = None
        self._cancel_seen = False
        self._stop_current: Optional[Callable[[], None]] = None

    @property
    def current_job_id(self) -> Optional[int]:
        return self._current_job_id

    # --- Web_App side -------------------------------------------------------

    async def enqueue(
        self, manga_id: int, scope: DownloadScope, volume_label: Optional[str] = None
    ) -> Optional[int]:
        if scope not in SCOPES:
            raise ValueError(f"unknown download scope {scope!r}")
        if scope == SCOPE_ONE and not volume_label:
            raise ValueError("a single-volume download needs a volume label")
        return run_write(lambda s: self._enqueue_in(s, manga_id, scope, volume_label), self._session_factory)

    def _enqueue_in(
        self, session: Session, manga_id: int, scope: str, volume_label: Optional[str]
    ) -> Optional[int]:
        if not _lock_manga(session, manga_id):
            raise NotFoundError(f"manga {manga_id} does not exist")
        volumes = list(session.scalars(select(Volume).where(Volume.manga_id == manga_id)))
        if scope == SCOPE_ONE:
            candidates = [v for v in volumes if v.volume_label == volume_label]
            if not candidates:
                raise NotFoundError(f"manga {manga_id} has no volume {volume_label!r}")
        elif scope == SCOPE_MISSING:
            candidates = [v for v in volumes if v.file_state != FILE_DOWNLOADED]
        elif scope == SCOPE_ALL:
            candidates = volumes
        else:
            manga = session.get(Manga, manga_id)
            target = target_format(manga, read_settings_snapshot(session))
            holders = Counter(v.file_path for v in volumes if v.file_path)
            # A file holding several volumes is an import the user chose as it is; converting it
            # would link the copy to only one of them.
            candidates = [
                v
                for v in volumes
                if v.file_path
                and v.file_state == FILE_DOWNLOADED
                and _file_format(v) != target
                and holders[v.file_path] == 1
            ]
        busy = _active_labels(session, manga_id)
        labels = [v.volume_label for v in _ordered(candidates) if v.volume_label not in busy]
        if not labels:
            return None
        now = utc_now()
        job = DownloadJob(
            manga_id=manga_id,
            scope=scope,
            volume_labels=labels,
            state=STATE_QUEUED,
            cancel_requested=False,
            created_at=now,
            updated_at=now,
        )
        session.add(job)
        if scope != SCOPE_CONVERT:
            _mark_volumes_queued(session, manga_id, labels, keep_linked=scope == SCOPE_ONE)
        session.flush()
        return job.id

    async def cancel(self, job_id: int) -> CancelOutcome:
        return run_write(lambda s: self._cancel_in(s, job_id), self._session_factory)

    def _cancel_in(self, session: Session, job_id: int) -> CancelOutcome:
        now = utc_now()
        changed = session.execute(
            update(DownloadJob)
            .where(DownloadJob.id == job_id, DownloadJob.state == STATE_QUEUED)
            .values(state=STATE_CANCELLED, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if changed == 1:
            _release_volumes(session, session.get(DownloadJob, job_id))
            return "cancelled"
        # Zero rows: the worker already claimed the job, so ask it to stop the job instead.
        flagged = session.execute(
            update(DownloadJob)
            .where(DownloadJob.id == job_id, DownloadJob.state.in_(RUNNING_STATES))
            .values(cancel_requested=True, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if flagged == 1:
            return "cancel_requested"
        job = session.get(DownloadJob, job_id)
        if job is None:
            raise NotFoundError(f"download job {job_id} does not exist")
        if job.state == STATE_CANCELLED:
            return "cancelled"
        raise ConflictError(f"download job {job_id} has already finished")

    async def retry(self, job_id: int) -> None:
        run_write(lambda s: self._retry_in(s, job_id), self._session_factory)

    def _retry_in(self, session: Session, job_id: int) -> None:
        now = utc_now()
        # created_at moves to now so the retried job joins the back of the FIFO queue.
        changed = session.execute(
            update(DownloadJob)
            .where(DownloadJob.id == job_id, DownloadJob.state == STATE_FAILED)
            .values(
                state=STATE_QUEUED,
                error_message=None,
                cancel_requested=False,
                progress=None,
                created_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        ).rowcount
        job = session.get(DownloadJob, job_id)
        if job is None:
            raise NotFoundError(f"download job {job_id} does not exist")
        if changed != 1:
            raise ConflictError(f"download job {job_id} is {job.state}; only failed jobs can be retried")
        busy = _active_labels(session, job.manga_id, exclude_job_id=job_id)
        labels = [label for label in job.volume_labels or () if label not in busy]
        if job.volume_labels and not labels:
            # Raising rolls the requeue back, so the job stays failed.
            raise ConflictError(f"every volume of download job {job_id} is already queued in another job")
        if labels != list(job.volume_labels or ()):
            job.volume_labels = labels
        if job.scope != SCOPE_CONVERT and labels:
            _mark_volumes_queued(session, job.manga_id, labels, keep_linked=job.scope == SCOPE_ONE)

    # --- Background_Worker side --------------------------------------------

    def claim_next_job(self, now: datetime) -> Optional[DownloadJob]:
        """Move the oldest queued job to downloading and return it, or None when the queue is empty."""
        oldest = (
            select(DownloadJob.id)
            .where(DownloadJob.state == STATE_QUEUED)
            .order_by(DownloadJob.created_at, DownloadJob.id)
            .limit(1)
            .scalar_subquery()
        )

        def _claim(session: Session) -> Optional[DownloadJob]:
            # One statement, so a second claimer racing on the same row changes zero rows.
            job_id = session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == oldest, DownloadJob.state == STATE_QUEUED)
                .values(state=STATE_DOWNLOADING, progress=None, updated_at=now)
                .returning(DownloadJob.id)
                .execution_options(synchronize_session=False)
            ).scalar_one_or_none()
            return None if job_id is None else session.get(DownloadJob, job_id)

        return run_write(_claim, self._session_factory)

    def recover_on_startup(self) -> int:
        """Return every downloading or converting job to queued; such a job was interrupted."""
        recovered = run_write(
            lambda s: s.execute(
                update(DownloadJob)
                .where(DownloadJob.state.in_(RUNNING_STATES))
                .values(state=STATE_QUEUED, progress=None, updated_at=utc_now())
                .execution_options(synchronize_session=False)
            ).rowcount,
            self._session_factory,
        )
        self._remove_staging_root()
        return recovered

    def _remove_staging_root(self) -> None:
        # No job is running here, and a requeued job starts its staging again from scratch.
        try:
            with session_scope(self._session_factory) as session:
                # Read directly, so recovery never creates the settings row.
                root = session.scalar(select(AppSettings.library_root).where(AppSettings.id == 1)) or ""
            if not root.strip():
                return
            staging = safe_join(root, STAGING_DIR)
            if staging.exists():
                shutil.rmtree(staging)
        except Exception as exc:
            logger.warning("Could not remove leftover staged downloads: %s", exc)

    def check_cancel(self) -> bool:
        """Stop the running subprocess when the current job has been asked to cancel."""
        job_id = self._current_job_id
        if job_id is None:
            return False
        if self._cancel_seen or self._cancel_flag(job_id):
            self._request_stop()
            return True
        return False

    async def run_job(self, job: DownloadJob, ctx: Any) -> str:
        """Run a claimed job to its end and return the state it was left in."""
        self._current_job_id = job.id
        self._cancel_seen = False
        try:
            loaded = self._load(job.id)
            if loaded is None:
                # The job went away with its manga while it waited.
                return STATE_CANCELLED
            job, manga, settings = loaded
            if job.cancel_requested:
                self._cancel_seen = True
                return self._finish(job, STATE_CANCELLED, ctx)
            if job.scope == SCOPE_CONVERT:
                return await self._run_convert_job(job, manga, settings, ctx)
            return await self._run_download_job(job, manga, settings, ctx)
        except asyncio.CancelledError:
            # The worker is stopping; the job runs again after the next start.
            self._requeue(job.id, ctx)
            raise
        except Exception as exc:
            logger.exception("Download job %s failed", job.id)
            return self._finish(job, STATE_FAILED, ctx, str(exc) or exc.__class__.__name__)
        finally:
            self._current_job_id = None
            self._stop_current = None

    async def _run_download_job(
        self, job: DownloadJob, manga: Manga, settings: SettingsSnapshot, ctx: Any
    ) -> str:
        if not is_uuid(manga.mangadex_id):
            return self._finish(job, STATE_FAILED, ctx, "The stored MangaDex ID is not a valid UUID.")
        # None when a cancel cut the lookup short; the loop below then sees the cancel.
        groups = await self._watched(job.id, ctx, self._external_only_groups(manga, settings, ctx)) or ()
        linked = self._linked_volume(job)
        if linked is not None:
            return await self._run_staged_download(job, manga, settings, ctx, groups, linked)
        writer = _ProgressWriter(self, job.id, ctx)
        error, requeued = await self._download_ranges(job, manga, settings, ctx, groups, writer)
        if requeued:
            return STATE_QUEUED
        # Files finished before a cancel or a failure are still linked.
        files = self._register(manga, job, ctx)
        if self._cancel_seen:
            return self._finish(job, STATE_CANCELLED, ctx)
        if error:
            return self._finish(job, STATE_FAILED, ctx, error)
        if files is None:
            return STATE_FAILED
        root = settings.library_root
        files = [path if path.is_absolute() else safe_join(root, path) for path in files]
        target = target_format(manga, settings)
        errors: list[str] = []
        if is_converted_format(target):
            self._set_state(job.id, STATE_CONVERTING, ctx)
            epubs = [path for path in files if path.suffix.lower() == ".epub"]
            for number, path in enumerate(epubs, start=1):
                if self._cancel_seen or self._cancel_flag(job.id):
                    self._cancel_seen = True
                    break
                writer.offer(converting_snapshot(number, len(epubs)), force=True)
                converted = await self._convert_one(job, manga, settings, ctx, path, target, errors)
                if converted is None and self._cancel_seen:
                    break
        elif target in COVER_FORMATS:
            for path in files:
                if path.suffix.lower() == "." + target and not self._cancel_seen:
                    await self._embed_cover(job, manga, settings, ctx, path)
        if self._cancel_seen:
            return self._finish(job, STATE_CANCELLED, ctx)
        if errors:
            return self._finish(job, STATE_FAILED, ctx, "\n".join(errors))
        return self._finish(job, STATE_COMPLETED, ctx)

    async def _download_ranges(
        self,
        job: DownloadJob,
        manga: Manga,
        settings: SettingsSnapshot,
        ctx: Any,
        groups: tuple[str, ...],
        writer: _ProgressWriter,
        downloader_settings: Optional[SettingsSnapshot] = None,
    ) -> tuple[Optional[str], bool]:
        """Run the Downloader for each of the job's volume ranges; return the error and whether the job was requeued."""
        ranges = self._volume_ranges(job)
        tracker = ProgressTracker(self._plan_progress(job, settings, ranges))
        writer.offer(tracker.snapshot(), force=True)
        for index, volume_range in enumerate(ranges):
            if self._cancel_seen or self._cancel_flag(job.id):
                self._cancel_seen = True
                break
            tracker.start_run(index)
            try:
                result = await self._watched(
                    job.id,
                    ctx,
                    ctx.downloader.run(
                        manga,
                        downloader_settings or settings,
                        volume_range,
                        group_blacklist=groups,
                        on_line=self._progress_callback(job.id, tracker, writer),
                    ),
                    ctx.downloader.terminate,
                )
            except (DownloadError, ValueError, OSError) as exc:
                tracker.end_run(success=False)
                writer.offer(tracker.snapshot(), force=True)
                return str(exc) or exc.__class__.__name__, False
            succeeded = result is not None and not result.terminated and _downloader_error(result) is None
            tracker.end_run(success=succeeded)
            writer.offer(tracker.snapshot(), force=True)
            if self._cancel_seen:
                break
            if result.terminated and not result.timed_out:
                # Stopped from outside without a cancel request, i.e. the worker is shutting down.
                self._requeue(job.id, ctx)
                return None, True
            error = _downloader_error(result)
            if error:
                return error, False
        return None, False

    def _linked_volume(self, job: DownloadJob) -> Optional[tuple[int, str]]:
        """Id and file path of a single-volume job's volume when it already has a file, else None."""
        if job.scope != SCOPE_ONE or len(job.volume_labels or ()) != 1:
            return None
        with session_scope(self._session_factory) as session:
            row = session.execute(
                select(Volume.id, Volume.file_path).where(
                    Volume.manga_id == job.manga_id,
                    Volume.volume_label == job.volume_labels[0],
                    Volume.file_state == FILE_DOWNLOADED,
                    Volume.file_path.is_not(None),
                )
            ).first()
        return None if row is None else (row.id, row.file_path)

    async def _run_staged_download(
        self,
        job: DownloadJob,
        manga: Manga,
        settings: SettingsSnapshot,
        ctx: Any,
        groups: tuple[str, ...],
        linked: tuple[int, str],
    ) -> str:
        """Re-download a volume outside its manga folder and replace the linked file only once it succeeded."""
        volume_id, old_path = linked
        try:
            # Checked first, as an unset Library_Root would otherwise resolve to the current directory.
            manga_folder(settings.library_root, manga, settings)
            staging = safe_join(settings.library_root, STAGING_DIR, f"job-{job.id}")
        except ValueError as exc:
            return self._finish(job, STATE_FAILED, ctx, f"Could not prepare a download folder: {exc}")
        try:
            staged_settings = replace(settings, library_root=str(staging))
            try:
                shutil.rmtree(staging, ignore_errors=True)
                folder = manga_folder(staging, manga, settings)
                folder.mkdir(parents=True)
            except (OSError, ValueError) as exc:
                return self._finish(job, STATE_FAILED, ctx, f"Could not prepare a download folder: {exc}")
            writer = _ProgressWriter(self, job.id, ctx)
            error, requeued = await self._download_ranges(
                job, manga, settings, ctx, groups, writer, downloader_settings=staged_settings
            )
            if requeued:
                return STATE_QUEUED
            if self._cancel_seen:
                return self._finish(job, STATE_CANCELLED, ctx)
            if error:
                return self._finish(job, STATE_FAILED, ctx, error)
            target = target_format(manga, settings)
            with session_scope(self._session_factory) as session:
                volumes = list(session.scalars(select(Volume).where(Volume.manga_id == manga.id)))
            staged = find_volume_file(folder, volume_id, volumes, target)
            if staged is None:
                logger.warning(
                    "Download job %s wrote no file for volume %s; the existing file stays linked",
                    job.id,
                    job.volume_labels[0],
                )
                return self._finish(job, STATE_COMPLETED, ctx)
            if is_converted_format(target) and staged.suffix.lower() == ".epub":
                self._set_state(job.id, STATE_CONVERTING, ctx)
                writer.offer(converting_snapshot(1, 1), force=True)
                errors: list[str] = []
                converted = await self._convert_one(job, manga, settings, ctx, staged, target, errors, link=False)
                if self._cancel_seen:
                    return self._finish(job, STATE_CANCELLED, ctx)
                if converted is None:
                    return self._finish(job, STATE_FAILED, ctx, "\n".join(errors) or "The conversion failed.")
                staged = converted
            elif target in COVER_FORMATS and staged.suffix.lower() == "." + target:
                await self._embed_cover(job, manga, settings, ctx, staged)
            if self._cancel_seen or self._cancel_flag(job.id):
                self._cancel_seen = True
                return self._finish(job, STATE_CANCELLED, ctx)
            try:
                self._install_staged(manga, settings, volume_id, old_path, staged)
            except OSError as exc:
                return self._finish(job, STATE_FAILED, ctx, f"Could not move the new file into the Library: {exc}")
            return self._finish(job, STATE_COMPLETED, ctx)
        finally:
            self._remove_staging(staging)

    def _install_staged(
        self, manga: Manga, settings: SettingsSnapshot, volume_id: int, old_path: str, staged: Path
    ) -> None:
        """Move a staged file into the manga folder, link it, then remove the file it replaced."""
        root = Path(settings.library_root).resolve()
        folder = manga_folder(settings.library_root, manga, settings)
        folder.mkdir(parents=True, exist_ok=True)
        dest = safe_join(folder, staged.name)
        try:
            os.replace(staged, dest)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            # Another filesystem: copy beside the target first, so the swap itself stays atomic.
            part = dest.with_name(dest.name + ".part")
            try:
                shutil.copy2(staged, part)
                os.replace(part, dest)
            finally:
                part.unlink(missing_ok=True)
        relative = dest.relative_to(root).as_posix()
        fmt = staged.suffix.lower().lstrip(".")
        run_write(
            lambda s: s.execute(
                update(Volume)
                .where(Volume.id == volume_id)
                .values(file_path=relative, file_format=fmt, file_state=FILE_DOWNLOADED)
                .execution_options(synchronize_session=False)
            ),
            self._session_factory,
        )
        if old_path == relative:
            return
        with session_scope(self._session_factory) as session:
            still_linked = session.scalar(select(Volume.id).where(Volume.file_path == old_path).limit(1))
        if still_linked is not None:
            # An imported file holding other volumes too stays theirs.
            return
        # The old file goes only after the new one is linked, e.g. an EPUB replaced by AZW3.
        try:
            safe_join(root, old_path).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            logger.warning("Could not remove the replaced file %s: %s", old_path, exc)

    @staticmethod
    def _remove_staging(staging: Path) -> None:
        shutil.rmtree(staging, ignore_errors=True)
        try:
            # Only succeeds once no other staged download is left.
            staging.parent.rmdir()
        except OSError:
            pass

    async def _external_only_groups(
        self, manga: Manga, settings: SettingsSnapshot, ctx: Any
    ) -> tuple[str, ...]:
        """Scanlation groups whose chapters of this manga are all external, for the Downloader to skip."""
        client = getattr(ctx, "mangadex_client", None)
        if client is None:
            return ()
        language = settings.preferred_language
        try:
            hosted = await client.get_chapters(manga.mangadex_id, language)
            external = await client.get_external_chapters(manga.mangadex_id, language)
        except MangaDexError as exc:
            # The launcher already drops external chapters, so the download can go ahead without this.
            logger.warning("External chapter groups of manga %s could not be fetched: %s", manga.mangadex_id, exc)
            return ()
        hosted_groups = {group for chapter in hosted for group in chapter.group_ids}
        external_groups = {group for chapter in external for group in chapter.group_ids}
        kept = sorted(external_groups & hosted_groups)
        if kept:
            # Their external copies are dropped from the feed by the launcher, so their hosted chapters stay.
            logger.info(
                "Groups with hosted and external chapters of manga %s are kept: %s",
                manga.mangadex_id,
                ", ".join(kept),
            )
        return tuple(sorted(external_groups - hosted_groups))

    async def _run_convert_job(
        self, job: DownloadJob, manga: Manga, settings: SettingsSnapshot, ctx: Any
    ) -> str:
        self._set_state(job.id, STATE_CONVERTING, ctx)
        target = target_format(manga, settings)
        root = settings.library_root
        with session_scope(self._session_factory) as session:
            linked = [
                (v.volume_label, v.file_path)
                for v in _ordered(
                    list(
                        session.scalars(
                            select(Volume).where(
                                Volume.manga_id == manga.id,
                                Volume.volume_label.in_(job.volume_labels or []),
                                Volume.file_path.is_not(None),
                            )
                        )
                    )
                )
                if _file_format(v) != target
            ]
        errors: list[str] = []
        writer = _ProgressWriter(self, job.id, ctx)
        for number, (label, file_path) in enumerate(linked, start=1):
            if self._cancel_seen or self._cancel_flag(job.id):
                self._cancel_seen = True
                break
            writer.offer(converting_snapshot(number, len(linked)), force=True)
            source = safe_join(root, file_path)
            if not source.is_file():
                errors.append(f"Vol. {label}: file not found")
                continue
            converted = await self._convert_one(job, manga, settings, ctx, source, target, errors, label)
            if converted is None and self._cancel_seen:
                break
        if self._cancel_seen:
            return self._finish(job, STATE_CANCELLED, ctx)
        if errors:
            return self._finish(job, STATE_FAILED, ctx, "\n".join(errors))
        return self._finish(job, STATE_COMPLETED, ctx)

    async def _convert_one(
        self,
        job: DownloadJob,
        manga: Manga,
        settings: SettingsSnapshot,
        ctx: Any,
        source: Path,
        target: str,
        errors: list[str],
        label: Optional[str] = None,
        *,
        link: bool = True,
    ) -> Optional[Path]:
        try:
            converted = await self._watched(job.id, ctx, ctx.converter.convert(source, target))
        except ConversionError as exc:
            # The Converter keeps the source file, so its link stays as it was.
            errors.append(f"Vol. {label}: {exc}" if label else str(exc) or source.name)
            return None
        if converted is None:
            return None
        # A staged file is linked when it is moved into the Library, not here.
        if link:
            self._link_converted(manga.id, settings.library_root, source, Path(converted), target)
        if target in COVER_FORMATS:
            await self._embed_cover(job, manga, settings, ctx, Path(converted))
        return Path(converted)

    async def _embed_cover(
        self, job: DownloadJob, manga: Manga, settings: SettingsSnapshot, ctx: Any, file_path: Path
    ) -> None:
        cover = self._cover_path(manga, settings)
        if cover is None:
            return
        try:
            await self._watched(job.id, ctx, ctx.converter.embed_cover(file_path, cover))
        except (ConversionError, OSError) as exc:
            # A missing cover is not worth failing the job; the file stays usable.
            logger.warning("Cover embedding failed for %s: %s", file_path.name, exc)

    # --- progress -----------------------------------------------------------

    def _plan_progress(
        self, job: DownloadJob, settings: SettingsSnapshot, ranges: list[Optional[tuple[str, str]]]
    ) -> Optional[list[RunPlan]]:
        try:
            with session_scope(self._session_factory) as session:
                return plan_runs(session, job.manga_id, settings.preferred_language, ranges)
        except Exception:
            # Without a plan the bar has no total; the download itself is unaffected.
            logger.exception("Could not plan the progress of download job %s", job.id)
            return None

    @staticmethod
    def _progress_callback(job_id: int, tracker: ProgressTracker, writer: _ProgressWriter) -> Callable[[str], None]:
        failed = False

        def on_line(line: str) -> None:
            nonlocal failed
            if failed:
                return
            try:
                changed, force = tracker.feed(line)
                if changed:
                    writer.offer(tracker.snapshot(), force)
            except Exception:
                failed = True
                logger.exception("Could not track the progress of download job %s", job_id)

        return on_line

    def _write_progress(self, job_id: int, progress: Optional[dict[str, Any]]) -> None:
        """Store a running job's progress in one attempt; never raises."""
        try:
            with session_scope(self._session_factory) as session:
                connection = session.connection()
                # A busy database skips this cosmetic write instead of holding up cancel checks.
                connection.exec_driver_sql("PRAGMA busy_timeout=0")
                try:
                    session.execute(
                        update(DownloadJob)
                        .where(DownloadJob.id == job_id, DownloadJob.state.in_(RUNNING_STATES))
                        .values(progress=progress)
                        .execution_options(synchronize_session=False)
                    )
                finally:
                    connection.exec_driver_sql(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        except OperationalError as exc:
            if _is_locked(exc):
                logger.debug("Skipped a progress write for download job %s: the database is busy", job_id)
            else:
                logger.warning("Could not store the progress of download job %s: %s", job_id, exc)
        except Exception as exc:
            logger.warning("Could not store the progress of download job %s: %s", job_id, exc)

    # --- helpers ------------------------------------------------------------

    async def _watched(
        self,
        job_id: int,
        ctx: Any,
        work: Awaitable[Any],
        stop: Optional[Callable[[], None]] = None,
    ) -> Any:
        """Await ``work`` while polling the cancel flag; return None when a cancel cut it short."""
        task = asyncio.ensure_future(work)
        self._stop_current = stop or task.cancel
        watcher = asyncio.ensure_future(self._watch_cancel(job_id, ctx, task))
        try:
            # wait() rather than await, so a cancel of ``task`` by the watcher does not look like our own.
            await asyncio.wait({task})
        except asyncio.CancelledError:
            if stop is not None:
                stop()
            task.cancel()
            raise
        finally:
            watcher.cancel()
            self._stop_current = None
        if task.cancelled():
            return None
        return task.result()

    async def _watch_cancel(self, job_id: int, ctx: Any, task: asyncio.Future) -> None:
        while not task.done():
            await self._sleep(ctx, self._cancel_poll_seconds)
            if not task.done() and self._cancel_flag(job_id):
                self._request_stop()
                return

    def _request_stop(self) -> None:
        self._cancel_seen = True
        if self._stop_current is not None:
            self._stop_current()

    @staticmethod
    async def _sleep(ctx: Any, seconds: float) -> None:
        clock = getattr(ctx, "clock", None)
        if clock is not None and hasattr(clock, "asleep"):
            await clock.asleep(seconds)
        else:
            await asyncio.sleep(seconds)

    @staticmethod
    def _now(ctx: Any) -> datetime:
        clock = getattr(ctx, "clock", None)
        return clock.now() if clock is not None and hasattr(clock, "now") else utc_now()

    def _cancel_flag(self, job_id: int) -> bool:
        with session_scope(self._session_factory) as session:
            return bool(
                session.scalar(select(DownloadJob.cancel_requested).where(DownloadJob.id == job_id))
            )

    def _load(self, job_id: int) -> Optional[tuple[DownloadJob, Manga, SettingsSnapshot]]:
        with session_scope(self._session_factory) as session:
            job = session.get(DownloadJob, job_id)
            if job is None:
                return None
            manga = session.get(Manga, job.manga_id)
            if manga is None:
                return None
            return job, manga, read_settings_snapshot(session)

    def _volume_ranges(self, job: DownloadJob) -> list[Optional[tuple[str, str]]]:
        """Split the job's volumes into contiguous runs; None asks for every volume."""
        wanted = set(job.volume_labels or ())
        with session_scope(self._session_factory) as session:
            labels = [
                v.volume_label
                for v in _ordered(list(session.scalars(select(Volume).where(Volume.manga_id == job.manga_id))))
            ]
        if labels and set(labels) <= wanted:
            return [None]
        ranges: list[Optional[tuple[str, str]]] = []
        start: Optional[str] = None
        previous: Optional[str] = None
        for label in labels:
            if label in wanted:
                start = start or label
                previous = label
            elif start is not None:
                ranges.append((start, previous))
                start = None
        if start is not None:
            ranges.append((start, previous))
        return ranges

    def _register(self, manga: Manga, job: DownloadJob, ctx: Any) -> Optional[list[Path]]:
        """Link downloaded files; None when registration failed and the job is already marked."""
        try:
            files = list(ctx.file_registrar.register_files(manga, job))
        except Exception as exc:
            logger.exception("File registration failed for download job %s", job.id)
            self._finish(job, STATE_FAILED, ctx, f"File registration failed: {exc}")
            return None
        # The registrar may record its own failure on the job instead of raising.
        with session_scope(self._session_factory) as session:
            state = session.scalar(select(DownloadJob.state).where(DownloadJob.id == job.id))
        if state == STATE_FAILED:
            return None
        return files

    def _link_converted(self, manga_id: int, root: str, source: Path, converted: Path, fmt: str) -> None:
        source = source.resolve()
        relative = converted.resolve().relative_to(Path(root).resolve()).as_posix()

        def _link(session: Session) -> None:
            volumes = session.scalars(
                select(Volume).where(Volume.manga_id == manga_id, Volume.file_path.is_not(None))
            )
            for volume in volumes:
                try:
                    linked = safe_join(root, volume.file_path)
                except ValueError:
                    continue
                if linked == source:
                    volume.file_path = relative
                    volume.file_format = fmt
                    volume.file_state = FILE_DOWNLOADED

        run_write(_link, self._session_factory)

    @staticmethod
    def _cover_path(manga: Manga, settings: SettingsSnapshot) -> Optional[Path]:
        if not manga.cover_path:
            return None
        cover = Path(manga.cover_path)
        if not cover.is_absolute():
            try:
                cover = safe_join(settings.library_root, cover)
            except ValueError:
                return None
        return cover if cover.is_file() else None

    def _set_state(self, job_id: int, state: str, ctx: Any) -> None:
        now = self._now(ctx)
        run_write(
            lambda s: s.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job_id)
                .values(state=state, updated_at=now)
                .execution_options(synchronize_session=False)
            ),
            self._session_factory,
        )

    def _requeue(self, job_id: int, ctx: Any) -> None:
        now = self._now(ctx)
        run_write(
            lambda s: s.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job_id, DownloadJob.state.in_(RUNNING_STATES))
                .values(state=STATE_QUEUED, progress=None, updated_at=now)
                .execution_options(synchronize_session=False)
            ),
            self._session_factory,
        )

    def _finish(self, job: DownloadJob, state: str, ctx: Any, error: Optional[str] = None) -> str:
        now = self._now(ctx)

        def _write(session: Session) -> None:
            session.execute(
                update(DownloadJob)
                .where(DownloadJob.id == job.id)
                .values(state=state, error_message=error, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            _release_volumes(session, job)

        run_write(_write, self._session_factory)
        job.state = state
        job.error_message = error
        return state
