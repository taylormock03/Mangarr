"""Link downloaded ebook files to Volume_Records and track files that disappear.

Registration runs in the Background_Worker after a download; the file state
refresh runs when a manga detail page is requested.
"""
from __future__ import annotations

import logging
import math
import os
import re
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from config.paths import UnsafePathError, safe_join
from models.models import DownloadJob, Volume
from services.database_utils import read_settings_snapshot, run_write, session_scope
from services.library_common import (
    NO_VOLUME_FILE_LABEL,
    NON_NUMERIC_SORT_KEY,
    UNKNOWN_VOLUME_LABEL,
    manga_folder,
    target_format,
    volume_sort_key,
)

logger = logging.getLogger(__name__)

EBOOK_EXTENSIONS = frozenset({".epub", ".cbz", ".pdf", ".mobi", ".azw3"})
_EBOOK_SUFFIXES = tuple(EBOOK_EXTENSIONS)

FILE_STATE_DOWNLOADED = "downloaded"
FILE_STATE_NOT_FOUND = "file-not-found"
JOB_STATE_FAILED = "failed"

# Greedy prefix takes the last "Vol. ", since a title may itself contain one.
_VOLUME_NAME_RE = re.compile(r"^(?:.* )?Vol\. (?P<label>.+)$")


def is_ebook_file(name: str | Path) -> bool:
    return os.fspath(name).lower().endswith(_EBOOK_SUFFIXES)


def parse_volume_label(name: str | Path) -> Optional[str]:
    """Return the label after "Vol. " in a file name, e.g. "10.5", "Unknown" or "None"."""
    match = _VOLUME_NAME_RE.match(Path(name).stem)
    if match is None:
        return None
    label = match.group("label").strip()
    return label or None


def _match_volume(label: str, volumes: list[Volume]) -> Optional[Volume]:
    for volume in volumes:
        if volume.volume_label == label:
            return volume
    if label == NO_VOLUME_FILE_LABEL:
        return next((v for v in volumes if v.volume_label == UNKNOWN_VOLUME_LABEL), None)
    # The Downloader writes "1" for a stored label such as "01" or "1.0".
    key = volume_sort_key(label)
    if math.isinf(key) or key == NON_NUMERIC_SORT_KEY:
        return None
    numeric = [v for v in volumes if v.sort_key == key]
    return numeric[0] if len(numeric) == 1 else None


def _format(path: Path) -> str:
    return path.suffix.lower().lstrip(".")


def _scan(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and is_ebook_file(p.name))


def _mark_job_failed(job: DownloadJob, message: str, session_factory: Optional[sessionmaker]) -> None:
    def write(session: Session) -> None:
        session.execute(
            update(DownloadJob)
            .where(DownloadJob.id == job.id)
            .values(state=JOB_STATE_FAILED, error_message=message)
        )

    try:
        run_write(write, session_factory)
    except Exception:
        logger.exception("Could not mark download job %s failed", job.id)
        return
    # Keep the caller's copy in step with the row.
    job.state = JOB_STATE_FAILED
    job.error_message = message


def register_files(
    manga: Any,
    job: Optional[DownloadJob] = None,
    *,
    session_factory: Optional[sessionmaker] = None,
) -> list[Path]:
    """Scan the manga folder and link each ebook file to its Volume_Record in one transaction.

    Returns the linked files. On failure the links are rolled back, ``job`` is
    marked failed with the error message, and the error is raised again.
    """
    try:
        with session_scope(session_factory) as session:
            settings = read_settings_snapshot(session)
        root = Path(settings.library_root).resolve()
        folder = manga_folder(settings.library_root, manga, settings)
        files = _scan(folder)
        preferred_format = target_format(manga, settings)

        def link(session: Session) -> list[Path]:
            volumes = list(session.scalars(select(Volume).where(Volume.manga_id == manga.id)))
            chosen: dict[int, tuple[Volume, Path]] = {}
            for path in files:
                label = parse_volume_label(path.name)
                volume = _match_volume(label, volumes) if label is not None else None
                if volume is None:
                    logger.warning(
                        "No volume of manga %s matches file %s; left unlinked",
                        manga.mangadex_id,
                        path.name,
                    )
                    continue
                current = chosen.get(volume.id)
                if current is None:
                    chosen[volume.id] = (volume, path)
                    continue
                kept, dropped = current[1], path
                # A volume holds one file; a Target_Format copy wins over a leftover in another format.
                if _format(path) == preferred_format and _format(kept) != preferred_format:
                    kept, dropped = path, kept
                    chosen[volume.id] = (volume, path)
                logger.info(
                    "File %s left unlinked; volume %s already has %s",
                    dropped.name,
                    volume.volume_label,
                    kept.name,
                )
            linked = []
            for volume, path in chosen.values():
                volume.file_path = path.relative_to(root).as_posix()
                volume.file_format = _format(path)
                volume.file_state = FILE_STATE_DOWNLOADED
                linked.append(path)
            return linked

        return run_write(link, session_factory)
    except Exception as exc:
        logger.error("File registration failed for manga %s: %s", getattr(manga, "mangadex_id", None), exc)
        if job is not None:
            _mark_job_failed(job, f"File registration failed: {exc}", session_factory)
        raise


def find_volume_file(
    folder: Path, volume_id: int, volumes: list[Volume], preferred_format: str
) -> Optional[Path]:
    """Return the ebook file in ``folder`` that belongs to one volume, matched as ``register_files`` does."""
    found: Optional[Path] = None
    for path in _scan(folder):
        label = parse_volume_label(path.name)
        volume = _match_volume(label, volumes) if label is not None else None
        if volume is None or volume.id != volume_id:
            continue
        if found is None or (_format(path) == preferred_format and _format(found) != preferred_format):
            found = path
    return found


def refresh_file_states(manga: Any, *, session_factory: Optional[sessionmaker] = None) -> None:
    """Mark each downloaded Volume_Record whose linked file no longer exists as file-not-found."""
    with session_scope(session_factory) as session:
        library_root = read_settings_snapshot(session).library_root
        linked = session.execute(
            select(Volume.id, Volume.file_path).where(
                Volume.manga_id == manga.id,
                Volume.file_state == FILE_STATE_DOWNLOADED,
                Volume.file_path.is_not(None),
            )
        ).all()
    if not linked:
        return
    if not library_root.strip():
        logger.warning("Library root is not set; file states of manga %s left unchanged", manga.id)
        return

    missing = []
    for volume_id, file_path in linked:
        try:
            exists = safe_join(library_root, file_path).is_file()
        except UnsafePathError:
            # A stored path outside the Library_Root is never looked at.
            exists = False
        if not exists:
            missing.append((volume_id, file_path))
    if not missing:
        return

    def write(session: Session) -> None:
        for volume_id, file_path in missing:
            # Conditional so a registration that ran meanwhile is not overwritten.
            session.execute(
                update(Volume)
                .where(
                    Volume.id == volume_id,
                    Volume.file_path == file_path,
                    Volume.file_state == FILE_STATE_DOWNLOADED,
                )
                .values(file_state=FILE_STATE_NOT_FOUND)
            )

    run_write(write, session_factory)
