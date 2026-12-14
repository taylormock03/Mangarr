"""Library_Service management: deleting manga and volume files, Custom_Title, Format_Override and renaming.

Every write first takes the SQLite write lock with an UPDATE of the manga row, so
the Background_Worker cannot claim a Download_Job for that manga between the
"is a job running" check and the file operations that follow it.
"""
from __future__ import annotations

import logging
import os
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Union

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from app.validators import ValidationError, safe_name, validate_custom_title
from config.paths import UnsafePathError, safe_join
from models.models import DownloadJob, Manga, Volume, WorkerRequest, utc_now
from services import worker_requests
from services.database_utils import read_settings_snapshot, run_write, session_scope
from services.errors import ConflictError, NotFoundError
from services.library_common import (
    CONVERTED_FORMATS,
    NATIVE_FORMATS,
    NO_VOLUME_FILE_LABEL,
    UNKNOWN_VOLUME_LABEL,
    display_title,
)

logger = logging.getLogger(__name__)

RUNNING_JOB_STATES = ("downloading", "converting")
FORMAT_OVERRIDE_VALUES = NATIVE_FORMATS | CONVERTED_FORMATS
COLLISION_SUFFIX_LENGTH = 8

RENAME_RENAMED = "renamed"
RENAME_UNCHANGED = "unchanged"
RENAME_POSTPONED = "postponed"

JOB_RUNNING_MESSAGE = (
    "A download or conversion of this manga is running. "
    "Wait for it to finish or cancel it, then try again."
)


class JobRunningError(ConflictError):
    """A Download_Job of the manga is downloading or converting."""

    def __init__(self, message: str = JOB_RUNNING_MESSAGE):
        super().__init__(message)


class RenameError(Exception):
    """Renaming on disk failed; every name changed by the attempt was restored."""


@dataclass(frozen=True)
class RenameOutcome:
    status: str
    # Folder name relative to the Library_Root after the operation; None when postponed.
    folder: Optional[str] = None
    request_id: Optional[int] = None


class _Postpone(Exception):
    # Raised inside the transaction so it rolls back before the Worker_Request is created.
    pass


def _record_id(value: Union[Any, int]) -> int:
    return value if isinstance(value, int) else value.id


def _lock_manga(session: Session, manga_id: int) -> None:
    # SQLite takes the write lock on the first write, so every later read in the transaction is current.
    result = session.execute(
        update(Manga).where(Manga.id == manga_id).values(updated_at=utc_now())
    )
    if result.rowcount != 1:
        raise NotFoundError(f"manga {manga_id} does not exist")


def _job_running(session: Session, manga_id: int) -> bool:
    query = select(DownloadJob.id).where(
        DownloadJob.manga_id == manga_id, DownloadJob.state.in_(RUNNING_JOB_STATES)
    )
    return session.scalars(query.limit(1)).first() is not None


def _library_root(settings: Any) -> Path:
    # An unset Library_Root would otherwise resolve to the current directory.
    if not str(settings.library_root or "").strip():
        raise ValueError("library root is not set")
    return Path(settings.library_root).resolve()


def _refuse(path: Any, reason: str) -> UnsafePathError:
    logger.warning("Refused file operation on %r: %s", str(path), reason)
    return UnsafePathError(f"refused path {path}: {reason}")


def _manga_child(root: Path, name: str) -> Path:
    """Resolve a manga folder, which must be a direct child of the Library_Root."""
    try:
        path = safe_join(root, name)
    except UnsafePathError:
        raise _refuse(Path(root, name), "outside the Library_Root") from None
    # A child that resolves elsewhere (a symlink, "." or "") must never be deleted or renamed.
    if path.parent != root:
        raise _refuse(path, "not a folder directly inside the Library_Root")
    return path


def _library_file(root: Path, relative: str) -> Path:
    try:
        path = safe_join(root, relative)
    except UnsafePathError:
        raise _refuse(Path(root, relative), "outside the Library_Root") from None
    if path == root or path.is_dir():
        raise _refuse(path, "not a file inside the Library_Root")
    return path


def _first_part(relative: Optional[str]) -> Optional[str]:
    if not relative:
        return None
    parts = Path(relative).parts
    return parts[0] if len(parts) > 1 else None


def _cover_location(manga: Manga, root: Path) -> Optional[Path]:
    if not manga.cover_path:
        return None
    path = Path(manga.cover_path)
    return (path if path.is_absolute() else root / path).resolve()


def _fallback_folder_name(title: Optional[str], mangadex_id: Optional[str]) -> str:
    return safe_name(title or "") or safe_name(mangadex_id or "")


def _current_folder_name(manga: Manga, root: Path) -> Optional[str]:
    """Where the manga's files live now, which differs from its Display_Title until a rename runs."""
    if manga.folder_name:
        return manga.folder_name
    counts = Counter(
        part for part in (_first_part(v.file_path) for v in manga.volumes) if part is not None
    )
    if counts:
        return counts.most_common(1)[0][0]
    cover = _cover_location(manga, root)
    if cover is not None and cover.is_relative_to(root):
        part = _first_part(cover.relative_to(root).as_posix())
        if part is not None:
            return part
    # manga.title caches the Display_Title the folder was last named from.
    return _fallback_folder_name(manga.title, manga.mangadex_id) or None


def _other_folder_names(session: Session, manga_id: Optional[int]) -> set[str]:
    names: set[str] = set()
    for title, mangadex_id, folder_name in session.execute(
        select(Manga.title, Manga.mangadex_id, Manga.folder_name).where(Manga.id != manga_id)
    ):
        names.add(folder_name or _fallback_folder_name(title, mangadex_id))
    for (file_path,) in session.execute(
        select(Volume.file_path).where(Volume.manga_id != manga_id, Volume.file_path.is_not(None))
    ):
        part = _first_part(file_path)
        if part is not None:
            names.add(part)
    # Casefolded because the Library_Root may sit on a case-insensitive filesystem.
    return {name.casefold() for name in names if name}


def _same_entry(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _cancel_queued_jobs(session: Session, manga_id: int) -> int:
    return session.execute(
        update(DownloadJob)
        .where(DownloadJob.manga_id == manga_id, DownloadJob.state == "queued")
        .values(state="cancelled", updated_at=utc_now())
    ).rowcount


# --- Deletion ---------------------------------------------------------------


def delete_manga(
    manga: Union[Manga, int],
    delete_files: bool,
    *,
    session_factory: Optional[sessionmaker] = None,
) -> int:
    """Cancel the queued jobs and delete the Manga_Record, and its folder when asked.

    Returns the number of queued Download_Jobs cancelled.
    """
    manga_id = _record_id(manga)

    def _delete(session: Session) -> int:
        _lock_manga(session, manga_id)
        if _job_running(session, manga_id):
            raise JobRunningError()
        record = session.get(Manga, manga_id)
        folder = None
        shared_files: list[Path] = []
        if delete_files:
            root = _library_root(read_settings_snapshot(session))
            name = _current_folder_name(record, root)
            folder = _manga_child(root, name) if name else None
            if name and name.casefold() in _other_folder_names(session, manga_id):
                # Another manga uses the same folder, so only this manga's own files may go.
                logger.warning("Folder %r is shared with another manga; deleting only linked files", name)
                folder = None
                shared_files = [_library_file(root, v.file_path) for v in record.volumes if v.file_path]
        cancelled = _cancel_queued_jobs(session, manga_id)
        session.delete(record)
        session.flush()
        # Removed before the commit, so a failure keeps the record and the user can retry.
        if folder is not None and folder.exists():
            shutil.rmtree(folder)
        for path in shared_files:
            path.unlink(missing_ok=True)
        return cancelled

    return run_write(_delete, session_factory)


def delete_volume_file(
    volume: Union[Volume, int],
    *,
    session_factory: Optional[sessionmaker] = None,
) -> None:
    """Delete the file linked to a Volume_Record and mark every volume of the manga holding it missing."""
    volume_id = _record_id(volume)

    def _delete(session: Session) -> None:
        manga_id = session.scalar(select(Volume.manga_id).where(Volume.id == volume_id))
        if manga_id is None:
            raise NotFoundError(f"volume {volume_id} does not exist")
        _lock_manga(session, manga_id)
        if _job_running(session, manga_id):
            raise JobRunningError()
        record = session.get(Volume, volume_id)
        if record is None:
            raise NotFoundError(f"volume {volume_id} does not exist")
        path = None
        holders = [record]
        if record.file_path:
            path = _library_file(_library_root(read_settings_snapshot(session)), record.file_path)
            # An imported file can hold several volumes; once it is gone none of them has it.
            holders = list(
                session.scalars(
                    select(Volume).where(Volume.manga_id == manga_id, Volume.file_path == record.file_path)
                )
            )
        for holder in holders:
            holder.file_path = None
            holder.file_format = None
            holder.file_state = "missing"
        session.flush()
        if path is not None:
            path.unlink(missing_ok=True)

    run_write(_delete, session_factory)


# --- Custom_Title and Format_Override ---------------------------------------


def set_custom_title(
    manga: Union[Manga, int],
    custom_title: Optional[str],
    *,
    user_id: Optional[int] = None,
    session_factory: Optional[sessionmaker] = None,
) -> RenameOutcome:
    """Store or clear (None) the Custom_Title, then rename to the new Display_Title."""
    manga_id = _record_id(manga)
    value = None if custom_title is None else validate_custom_title(custom_title)

    def _store(session: Session) -> None:
        result = session.execute(
            update(Manga)
            .where(Manga.id == manga_id)
            .values(custom_title=value, updated_at=utc_now())
        )
        if result.rowcount != 1:
            raise NotFoundError(f"manga {manga_id} does not exist")

    run_write(_store, session_factory)
    return apply_rename(manga_id, user_id=user_id, session_factory=session_factory)


def set_format_override(
    manga: Union[Manga, int],
    value_or_none: Optional[str],
    *,
    session_factory: Optional[sessionmaker] = None,
) -> Optional[str]:
    """Store or clear the Format_Override; returns the stored value."""
    manga_id = _record_id(manga)
    value = (value_or_none or "").strip().lower() or None
    if value is not None and value not in FORMAT_OVERRIDE_VALUES:
        raise ValidationError("format_override", f"Unknown format: {value_or_none}")

    def _store(session: Session) -> None:
        result = session.execute(
            update(Manga)
            .where(Manga.id == manga_id)
            .values(format_override=value, updated_at=utc_now())
        )
        if result.rowcount != 1:
            raise NotFoundError(f"manga {manga_id} does not exist")

    run_write(_store, session_factory)
    return value


# --- Rename -----------------------------------------------------------------


def _target_folder_name(
    session: Session, manga: Manga, base: str, old_name: Optional[str], root: Path
) -> str:
    taken = _other_folder_names(session, manga.id)
    old_folder = root / old_name if old_name else None

    def collides(name: str) -> bool:
        if old_name and name.casefold() == old_name.casefold():
            return False
        if name.casefold() in taken:
            return True
        path = root / name
        # A stray folder that no record owns must not be merged into either.
        return os.path.lexists(path) and not (old_folder is not None and _same_entry(path, old_folder))

    return _first_free_name(base, manga.mangadex_id, collides)


def _suffixed_name(base: str, mangadex_id: str) -> str:
    return f"{base} ({mangadex_id[:COLLISION_SUFFIX_LENGTH]})"


def _first_free_name(base: str, mangadex_id: str, collides: Callable[[str], bool]) -> str:
    """``base``, else ``base`` with the collision suffix, else that name with the first free number."""
    if not collides(base):
        return base
    suffixed = _suffixed_name(base, mangadex_id)
    name = suffixed
    number = 2
    # Ends, because only finitely many records and folders can take names.
    while collides(name):
        name = f"{suffixed} ({number})"
        number += 1
    return name


def unique_folder_name(
    session: Session, manga_id: Optional[int], mangadex_id: str, base: str, root: Optional[Path]
) -> str:
    """``base``, else ``base`` with the collision suffix, else that name with the first free number,
    skipping every name another Manga_Record uses or a folder under ``root`` already has.

    ``manga_id`` is None for a manga that is not stored yet; ``root`` is None while no Library_Root is set.
    """
    taken = _other_folder_names(session, manga_id)

    def collides(name: str) -> bool:
        # A folder no record owns, such as one kept by a delete without files, must not be adopted.
        return name.casefold() in taken or (root is not None and os.path.lexists(root / name))

    return _first_free_name(base, mangadex_id, collides)


def _file_name(folder: str, volume: Volume, current: Path) -> str:
    # Same pattern the Downloader is asked for, so a later download replaces the renamed file instead of duplicating it.
    if volume.volume_label == UNKNOWN_VOLUME_LABEL:
        label = NO_VOLUME_FILE_LABEL
    else:
        label = safe_name(volume.volume_label or "")
    return f"{folder} Vol. {label}{current.suffix}" if label else current.name


def _label_part(label: str) -> str:
    return NO_VOLUME_FILE_LABEL if label == UNKNOWN_VOLUME_LABEL else safe_name(label or "")


def import_file_name(folder: str, chosen: Sequence[str], all_labels: Sequence[str], suffix: str) -> str:
    """Name for an imported file holding the ``chosen`` volumes; both label lists are in volume order."""
    if len(chosen) == 1:
        # Same pattern as a download, so file registration links a later scan of it to the same volume.
        label = _label_part(chosen[0])
        return f"{folder} Vol. {label}{suffix}" if label else f"{folder}{suffix}"
    if set(chosen) >= set(all_labels):
        return f"{folder} Complete{suffix}"
    positions = [all_labels.index(label) for label in chosen]
    parts = [part for part in (_label_part(label) for label in chosen) if part]
    contiguous = positions == list(range(positions[0], positions[0] + len(positions)))
    if contiguous and len(parts) == len(chosen) and UNKNOWN_VOLUME_LABEL not in chosen:
        return f"{folder} Vol. {parts[0]}-{parts[-1]}{suffix}"
    return f"{folder} Vol. {', '.join(parts)}{suffix}"


def _move(src: Path, dst: Path) -> None:
    # os.rename silently replaces an existing file on POSIX; only a case-only change may reuse the entry.
    if os.path.lexists(dst) and not _same_entry(src, dst):
        raise FileExistsError(f"{dst} already exists")
    os.rename(src, dst)


def _restore(done: list[tuple[Path, Path]]) -> None:
    for src, dst in reversed(done):
        try:
            os.rename(dst, src)
        except OSError as exc:
            logger.error("Could not restore %r to %r after a failed rename: %s", str(dst), str(src), exc)


def _rename_in(session: Session, manga_id: int) -> RenameOutcome:
    _lock_manga(session, manga_id)
    if _job_running(session, manga_id):
        raise _Postpone()
    manga = session.get(Manga, manga_id)
    settings = read_settings_snapshot(session)
    root = _library_root(settings)
    new_title = display_title(manga, settings)
    base = _fallback_folder_name(new_title, manga.mangadex_id)
    if not base:
        raise ValueError("manga has no usable folder name")

    old_name = _current_folder_name(manga, root)
    old_folder = _manga_child(root, old_name) if old_name else None
    new_name = _target_folder_name(session, manga, base, old_name, root)
    new_folder = _manga_child(root, new_name)

    moves: list[tuple[Path, Path]] = []
    if old_folder is not None and old_folder != new_folder and os.path.lexists(old_folder):
        moves.append((old_folder, new_folder))

    holders = Counter(volume.file_path for volume in manga.volumes if volume.file_path)
    targets: dict[str, str] = {}
    new_paths: dict[int, str] = {}
    for volume in manga.volumes:
        if not volume.file_path:
            continue
        relative = targets.get(volume.file_path)
        if relative is None:
            old_file = _library_file(root, volume.file_path)
            if old_folder is not None and old_file.is_relative_to(old_folder):
                current = new_folder / old_file.relative_to(old_folder)
            else:
                current = old_file
            if holders[volume.file_path] > 1:
                # A file holding several volumes has no single volume to name it after, so it keeps its name.
                renamed = current
            else:
                renamed = current.parent / _file_name(new_name, volume, current)
            target = _library_file(root, renamed.relative_to(root).as_posix())
            if current != target and os.path.lexists(old_file):
                moves.append((current, target))
            relative = target.relative_to(root).as_posix()
            targets[volume.file_path] = relative
        if relative != volume.file_path:
            new_paths[volume.id] = relative

    new_cover = manga.cover_path
    cover = _cover_location(manga, root)
    if cover is not None and old_folder is not None and cover.is_relative_to(old_folder):
        moved = new_folder / cover.relative_to(old_folder)
        new_cover = str(moved) if Path(manga.cover_path).is_absolute() else moved.relative_to(root).as_posix()

    manga.title = new_title
    manga.folder_name = new_name
    manga.cover_path = new_cover
    for volume in manga.volumes:
        if volume.id in new_paths:
            volume.file_path = new_paths[volume.id]
    session.flush()

    done: list[tuple[Path, Path]] = []
    try:
        for src, dst in moves:
            _move(src, dst)
            done.append((src, dst))
    except OSError as exc:
        _restore(done)
        logger.warning("Rename of manga %s failed and was rolled back: %s", manga.mangadex_id, exc)
        raise RenameError(f"could not rename the files of {new_title!r}: {exc}") from exc
    # Committed here rather than by run_write, so a failed commit can still put the old names back.
    try:
        session.commit()
    except BaseException:
        _restore(done)
        raise
    return RenameOutcome(RENAME_RENAMED if done or new_paths else RENAME_UNCHANGED, new_name)


def _pending_rename_id(manga_id: int, session_factory: Optional[sessionmaker]) -> Optional[int]:
    query = select(WorkerRequest.id).where(
        WorkerRequest.kind == worker_requests.KIND_RENAME,
        WorkerRequest.scope == str(manga_id),
        WorkerRequest.state == worker_requests.STATE_PENDING,
    )
    with session_scope(session_factory) as session:
        return session.scalars(query.limit(1)).first()


def apply_rename(
    manga: Union[Manga, int],
    *,
    user_id: Optional[int] = None,
    session_factory: Optional[sessionmaker] = None,
) -> RenameOutcome:
    """Rename the manga folder and linked files to the current Display_Title's Safe_Name.

    While a job of the manga is downloading or converting, creates (or reuses) a
    pending rename Worker_Request instead.
    """
    manga_id = _record_id(manga)
    try:
        return run_write(lambda s: _rename_in(s, manga_id), session_factory)
    except _Postpone:
        pass
    # One pending request is enough: the rename always reads the latest Display_Title.
    request_id = _pending_rename_id(manga_id, session_factory)
    if request_id is None:
        request_id = worker_requests.create(
            worker_requests.KIND_RENAME, manga_id, user_id=user_id, session_factory=session_factory
        ).id
    return RenameOutcome(RENAME_POSTPONED, None, request_id)
