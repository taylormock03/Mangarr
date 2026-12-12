"""Copies of Library files in a user's preferred format, made for Save to device.

The Web_App decides what Save to device offers and serves finished copies; only the
Background_Worker makes them. Copies live under ``<Data_Directory>/device-copies/<volume id>/``
and are named after a fingerprint of the Library file, so a changed file is never served from
an old copy. The file system is the cache index; no table records the copies.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from config.paths import PathLike, UnsafePathError, device_copy_dir, safe_join
from models.models import AppSettings, Volume
from services.database_utils import session_scope

logger = logging.getLogger(__name__)

DEVICE_FORMATS = ("epub", "cbz", "pdf", "mobi", "azw3")
DEVICE_FORMAT_LABELS = {"epub": "EPUB", "cbz": "CBZ", "pdf": "PDF", "mobi": "MOBI", "azw3": "AZW3"}
# What Calibre's ebook-convert reads and writes; it has no CBZ output.
COPY_SOURCE_FORMATS = frozenset(DEVICE_FORMATS)
COPY_TARGET_FORMATS = frozenset({"epub", "pdf", "mobi", "azw3"})
DEVICE_COPY_RETENTION_DAYS = 7
PART_SUFFIX = ".part"

PLAN_STORED = "stored"
PLAN_UNAVAILABLE = "unavailable"
PLAN_CONVERT = "convert"

_FINGERPRINT_RE = re.compile(r"[0-9a-f]{16}")


@dataclass(frozen=True)
class DevicePlan:
    """What Save to device gives a user for one Library file."""

    kind: str
    # The format the user receives.
    target: str
    # Why the Library file is served instead of the preferred format, when it is.
    reason: Optional[str] = None


def clean_format(value: Optional[str]) -> Optional[str]:
    """Return a known device format in lower case, or None for an unset or unknown value."""
    fmt = (value or "").strip().lower().lstrip(".")
    return fmt if fmt in DEVICE_FORMATS else None


def stored_format(file_format: Optional[str], file_path: Optional[str]) -> Optional[str]:
    """The format of a Library file, from the Volume row or else from the file name."""
    return clean_format(file_format) or (clean_format(PurePosixPath(file_path).suffix) if file_path else None)


def label(fmt: Optional[str]) -> str:
    return DEVICE_FORMAT_LABELS.get(fmt or "", fmt.upper() if fmt else "Library")


def plan(stored: Optional[str], preferred: Optional[str]) -> DevicePlan:
    """Decide whether Save to device serves the Library file or a converted copy.

    An unset or unknown preference, or one matching the file, serves the file as it is.
    """
    source = clean_format(stored)
    wanted = clean_format(preferred)
    if wanted is None or source is None or wanted == source:
        return DevicePlan(PLAN_STORED, source or "")
    if wanted not in COPY_TARGET_FORMATS:
        reason = f"Calibre cannot create {label(wanted)} files, so you get the {label(source)} file from the Library."
        return DevicePlan(PLAN_UNAVAILABLE, source, reason)
    return DevicePlan(PLAN_CONVERT, wanted)


def fingerprint(file_path: str, stat_result: os.stat_result) -> str:
    """Identify one version of a Library file; any rename, rewrite or touch gives a new value."""
    text = f"{file_path}\n{stat_result.st_size}\n{stat_result.st_mtime_ns}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def library_file(library_root: Optional[str], file_path: Optional[str]) -> Optional[Path]:
    """The Library file of a volume, or None when it is missing or lies outside the Library_Root."""
    # An unset Library_Root would otherwise resolve against the current directory.
    if not file_path or not (library_root or "").strip():
        return None
    try:
        path = safe_join(library_root, file_path)
    except UnsafePathError:
        return None
    return path if path.is_file() else None


def current_fingerprint(library_root: Optional[str], file_path: Optional[str]) -> Optional[str]:
    path = library_file(library_root, file_path)
    if path is None:
        return None
    try:
        return fingerprint(file_path, path.stat())
    except OSError:
        return None


def volume_dir(data_dir: PathLike, volume_id: int) -> Path:
    return device_copy_dir(data_dir) / str(int(volume_id))


def copy_path(data_dir: PathLike, volume_id: int, fingerprint_value: str, fmt: str) -> Path:
    """Where the copy of one file version in ``fmt`` is kept."""
    # Both parts become a file name, so only values Mangarr itself produces are accepted.
    if not _FINGERPRINT_RE.fullmatch(fingerprint_value or ""):
        raise ValueError(f"not a file fingerprint: {fingerprint_value!r}")
    if fmt not in COPY_TARGET_FORMATS:
        raise ValueError(f"not a copy format: {fmt!r}")
    return volume_dir(data_dir, volume_id) / f"{fingerprint_value}.{fmt}"


def request_scope(volume_id: int, fmt: str, fingerprint_value: str) -> str:
    """Worker_Request scope of one copy, so requests for the same copy are shared."""
    return f"{int(volume_id)}:{fmt}:{fingerprint_value}"


def _remove(path: Path) -> bool:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning("Could not remove the device copy %s: %s", path, exc)
        return False


def _remove_if_empty(folder: Path) -> None:
    try:
        folder.rmdir()
    except OSError:
        pass


def discard_stale(data_dir: PathLike, volume_id: int, keep: str) -> int:
    """Remove the copies of a volume that belong to other versions of its file."""
    folder = volume_dir(data_dir, volume_id)
    if not folder.is_dir():
        return 0
    removed = 0
    for entry in folder.iterdir():
        if entry.name.split(".", 1)[0] != keep or entry.name.endswith(PART_SUFFIX):
            removed += _remove(entry)
    return removed


def sweep(
    data_dir: PathLike, session_factory: Optional[sessionmaker] = None, now_ts: Optional[float] = None
) -> int:
    """Remove copies of deleted volumes, of older file versions, left-over partial files and copies
    older than the retention period; return how many entries were removed."""
    root = device_copy_dir(data_dir)
    if not root.is_dir():
        return 0
    folders = {int(entry.name): entry for entry in root.iterdir() if entry.is_dir() and entry.name.isdigit()}
    if not folders:
        return 0
    with session_scope(session_factory) as session:
        settings = session.get(AppSettings, 1)
        library_root = settings.library_root if settings is not None else None
        paths = dict(session.execute(select(Volume.id, Volume.file_path).where(Volume.id.in_(list(folders)))).all())
    cutoff = (time.time() if now_ts is None else now_ts) - DEVICE_COPY_RETENTION_DAYS * 24 * 60 * 60
    removed = 0
    for volume_id, folder in folders.items():
        # None for a deleted volume or one without a file, so all of its copies go.
        current = current_fingerprint(library_root, paths.get(volume_id))
        for entry in folder.iterdir():
            if current is None or entry.name.endswith(PART_SUFFIX) or entry.name.split(".", 1)[0] != current:
                removed += _remove(entry)
                continue
            try:
                expired = entry.stat().st_mtime < cutoff
            except OSError:
                continue
            if expired:
                removed += _remove(entry)
        _remove_if_empty(folder)
    return removed
