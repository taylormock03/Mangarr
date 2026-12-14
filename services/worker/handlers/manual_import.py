"""Manual-import Worker_Requests: move a waiting file into the Library and link it to the chosen volumes."""
from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.validators import is_uuid
from config.paths import safe_join, temp_dir
from models.models import Manga, Volume, utc_now
from services import manual_import, worker_requests
from services.database_utils import read_settings_snapshot, run_write, session_scope
from services.download_manager import SCOPE_MISSING
from services.errors import MangaDexError, NotFoundError
from services.library_add import add_manga
from services.library_common import UNKNOWN_VOLUME_LABEL, display_title, manga_folder
from services.library_manage import import_file_name
from services.worker import registry

logger = logging.getLogger(__name__)

GONE_MESSAGE = "The file is no longer waiting to be imported."
BAD_REQUEST_MESSAGE = "The import request does not name a file, a manga and its volumes."
LIBRARY_ROOT_MESSAGE = "The Library folder is not set. Set it in the settings first."
MANGA_GONE_MESSAGE = "The manga was deleted before the file could be imported."
VANISHED_VOLUME_MESSAGE = "Volume {label} is no longer listed for this manga."
MANGADEX_MESSAGE = "MangaDex could not be reached. Try again later."
FAILED_MESSAGE = "The import did not finish. The worker log has the details."


class ImportFailed(Exception):
    """The import stopped for a reason the Administrator is shown; nothing was moved."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _now(ctx: Any):
    clock = getattr(ctx, "clock", None)
    return clock.now() if clock is not None else None


def _payload(req: Any) -> tuple[str, str, list[str], bool, Optional[int]]:
    payload = req.payload or {}
    source = payload.get("source")
    mangadex_id = payload.get("mangadex_id")
    labels = payload.get("labels")
    if (
        not isinstance(source, str)
        or not is_uuid(mangadex_id)
        or not isinstance(labels, list)
        or not labels
        or not all(isinstance(label, str) for label in labels)
    ):
        raise ImportFailed(BAD_REQUEST_MESSAGE)
    return source, mangadex_id, labels, bool(payload.get("overwrite")), payload.get("user_id")


def _find_manga(mangadex_id: str) -> Optional[int]:
    with session_scope() as session:
        return session.scalar(select(Manga.id).where(Manga.mangadex_id == mangadex_id))


def _what(chosen: list[str], all_labels: list[str]) -> str:
    if len(chosen) == 1:
        return "the Unknown volume" if chosen[0] == UNKNOWN_VOLUME_LABEL else f"volume {chosen[0]}"
    if set(chosen) >= set(all_labels):
        return "the whole"
    positions = [all_labels.index(label) for label in chosen]
    if UNKNOWN_VOLUME_LABEL not in chosen and positions == list(range(positions[0], positions[0] + len(chosen))):
        return f"volumes {chosen[0]}-{chosen[-1]}"
    return manual_import.volume_names(chosen).replace("Volumes", "volumes", 1)


def _destination(
    folder: Path, name: str, suffix: str, root: Path, holders: dict[str, set[str]], chosen: set[str]
) -> Path:
    stem = name[: -len(suffix)] if suffix and name.endswith(suffix) else name
    number = 1
    while True:
        candidate = safe_join(folder, name if number == 1 else f"{stem} ({number}){suffix}")
        if not os.path.lexists(candidate):
            return candidate
        owners = holders.get(candidate.relative_to(root).as_posix())
        # Only the file of chosen volumes alone is replaced; anything else already there stays.
        if owners and owners <= chosen and candidate.is_file():
            return candidate
        number += 1


def _stage(source: Path, staged: Path) -> bool:
    """Move ``source`` next to its destination; True when it had to be copied from another filesystem."""
    try:
        os.replace(source, staged)
        return False
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    try:
        shutil.copy2(source, staged)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return True


def _link(
    session: Session, manga_id: int, chosen: list[str], relative: str, fmt: str, overwrite: bool
) -> list[str]:
    # Takes the write lock first, so no download of these volumes can be queued between the checks and the link.
    locked = session.execute(update(Manga).where(Manga.id == manga_id).values(updated_at=utc_now())).rowcount
    if locked != 1:
        raise ImportFailed(MANGA_GONE_MESSAGE)
    conflicts = manual_import.find_conflicts(session, manga_id, chosen)
    if conflicts.busy:
        raise ImportFailed(manual_import.busy_message(conflicts.busy))
    if conflicts.existing and not overwrite:
        raise ImportFailed(manual_import.existing_message([label for label, _ in conflicts.existing]))
    volumes = list(
        session.scalars(select(Volume).where(Volume.manga_id == manga_id, Volume.volume_label.in_(chosen)))
    )
    found = {volume.volume_label for volume in volumes}
    for label in chosen:
        if label not in found:
            raise ImportFailed(VANISHED_VOLUME_MESSAGE.format(label=label))
    replaced = []
    for volume in volumes:
        if volume.file_path and volume.file_path != relative:
            replaced.append(volume.file_path)
        volume.file_path = relative
        volume.file_format = fmt
        volume.file_state = manual_import.FILE_DOWNLOADED
    return replaced


def _remove_replaced(root: Path, replaced: list[str]) -> None:
    for old in dict.fromkeys(replaced):
        with session_scope() as session:
            still_linked = session.scalar(select(Volume.id).where(Volume.file_path == old).limit(1))
        if still_linked is not None:
            continue
        try:
            safe_join(root, old).unlink(missing_ok=True)
        except (OSError, ValueError) as exc:
            logger.warning("Could not remove the replaced file %s: %s", old, exc)


def _clean_up(entry: manual_import.ImportEntry) -> None:
    """Remove what the import emptied: the packed page images, their folder and the upload folder."""
    for image in entry.images:
        image.unlink(missing_ok=True)
    folders = []
    if entry.folder is not None:
        folders.append(safe_join(entry.root, entry.folder))
    if entry.origin == manual_import.ORIGIN_UPLOAD:
        folders.append(entry.root)
    for folder in folders:
        try:
            # Only succeeds when nothing else is left in it.
            folder.rmdir()
        except OSError:
            pass


def _install(
    request_id: int,
    data_dir: Any,
    entry: manual_import.ImportEntry,
    manga_id: int,
    labels: list[str],
    overwrite: bool,
) -> str:
    """Move the entry into the manga folder and link it; runs in a thread, as the file work can be long."""
    with session_scope() as session:
        manga = session.get(Manga, manga_id)
        if manga is None:
            raise ImportFailed(MANGA_GONE_MESSAGE)
        settings = read_settings_snapshot(session)
        title = display_title(manga, settings)
        try:
            folder = manga_folder(settings.library_root, manga, settings)
        except ValueError:
            raise ImportFailed(LIBRARY_ROOT_MESSAGE) from None
        volumes = sorted(manga.volumes, key=lambda v: (v.sort_key, v.volume_label))
        all_labels = [volume.volume_label for volume in volumes]
        holders: dict[str, set[str]] = {}
        for volume in volumes:
            if volume.file_path:
                holders.setdefault(volume.file_path, set()).add(volume.volume_label)
        for label in labels:
            if label not in all_labels:
                raise ImportFailed(VANISHED_VOLUME_MESSAGE.format(label=label))
        wanted = set(labels)
        chosen = [label for label in all_labels if label in wanted]
        conflicts = manual_import.find_conflicts(session, manga_id, chosen)
    if conflicts.busy:
        raise ImportFailed(manual_import.busy_message(conflicts.busy))
    if conflicts.existing and not overwrite:
        raise ImportFailed(manual_import.existing_message([label for label, _ in conflicts.existing]))

    root = Path(settings.library_root).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    packed: Optional[Path] = None
    source = entry.path
    if entry.kind == manual_import.KIND_IMAGES:
        packed = safe_join(temp_dir(data_dir), f"import-{request_id}.cbz")
        try:
            manual_import.pack_images(entry.images, packed)
        except BaseException:
            packed.unlink(missing_ok=True)
            raise
        source = packed
    suffix = entry.suffix
    dest = _destination(
        folder, import_file_name(folder.name, chosen, all_labels, suffix), suffix, root, holders, set(chosen)
    )
    # Hidden and not an ebook suffix, so a download's file scan of the folder never picks it up.
    staged = safe_join(folder, f".mangarr-import-{request_id}.part")
    try:
        copied = _stage(source, staged)
    except BaseException:
        if packed is not None:
            packed.unlink(missing_ok=True)
        raise
    relative = dest.relative_to(root).as_posix()
    fmt = suffix.lstrip(".")
    try:
        replaced = run_write(lambda s: _link(s, manga_id, chosen, relative, fmt, overwrite))
    except BaseException:
        # Nothing was linked, so the file goes back to where the Administrator left it.
        if copied:
            staged.unlink(missing_ok=True)
        else:
            os.replace(staged, source)
        if packed is not None:
            packed.unlink(missing_ok=True)
        raise
    os.replace(staged, dest)
    if copied:
        source.unlink(missing_ok=True)
    _remove_replaced(root, replaced)
    _clean_up(entry)
    return f"Imported {dest.name} as {_what(chosen, all_labels)} of {title}."


async def _import(req: Any, ctx: Any) -> str:
    source, mangadex_id, labels, overwrite, user_id = _payload(req)
    data_dir = ctx.config.data_dir
    try:
        entry = manual_import.resolve_entry(data_dir, source)
    except NotFoundError:
        raise ImportFailed(GONE_MESSAGE) from None
    settings = read_settings_snapshot()
    if not str(settings.library_root or "").strip():
        raise ImportFailed(LIBRARY_ROOT_MESSAGE)
    manga_id = _find_manga(mangadex_id)
    added = False
    if manga_id is None:
        # The imported volumes must not be queued; the others are once the file is linked.
        result = await add_manga(
            mangadex_id, user_id, ctx.mangadex_client, settings, ctx.download_manager, queue_downloads=False
        )
        if result.manga_id is None:
            raise ImportFailed(result.message)
        manga_id, added = result.manga_id, result.added
    try:
        message = await asyncio.to_thread(_install, req.id, data_dir, entry, manga_id, labels, overwrite)
    except ImportFailed:
        await _queue_the_rest(ctx, manga_id, added, settings)
        raise
    await _queue_the_rest(ctx, manga_id, added, settings)
    return message


async def _queue_the_rest(ctx: Any, manga_id: int, added: bool, settings: Any) -> None:
    if added and settings.auto_download:
        # As after a normal add, the volumes the file does not hold download on their own.
        await ctx.download_manager.enqueue(manga_id, SCOPE_MISSING)


async def handle_import(req: Any, ctx: Any) -> None:
    """Import the entry the request names and finish the request with the outcome."""
    try:
        state, message = worker_requests.STATE_COMPLETED, await _import(req, ctx)
    except ImportFailed as exc:
        state, message = worker_requests.STATE_FAILED, exc.message
    except MangaDexError as exc:
        logger.warning("Import request %s failed on MangaDex: %s", req.id, exc)
        state, message = worker_requests.STATE_FAILED, MANGADEX_MESSAGE
    except Exception:
        logger.exception("Import request %s failed", req.id)
        state, message = worker_requests.STATE_FAILED, FAILED_MESSAGE
    worker_requests.finish(req, state, message, now=_now(ctx))


def sweep_on_startup(ctx: Any) -> None:
    """Startup hook: remove old uploads nobody imported and page-image archives a stopped import left."""
    data_dir = ctx.config.data_dir
    try:
        removed = manual_import.sweep_uploads(data_dir, time.time())
        for leftover in temp_dir(data_dir).glob("import-*.cbz"):
            leftover.unlink(missing_ok=True)
    except Exception:
        # Leftovers only take up space, so a failed cleanup must not stop the worker.
        logger.exception("Could not clean up old import uploads")
        return
    if removed:
        logger.info(
            "Removed %d import upload%s older than %d days",
            removed,
            "" if removed == 1 else "s",
            manual_import.IMPORT_UPLOAD_RETENTION_DAYS,
        )


registry.register_request_handler(worker_requests.KIND_IMPORT, handle_import)
registry.register_startup_recovery(sweep_on_startup)
